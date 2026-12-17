
import copy
import random
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F

from sklearn.model_selection import train_test_split
from sklearn.preprocessing import LabelEncoder, StandardScaler
from sklearn.metrics import accuracy_score, f1_score, classification_report
from sklearn.utils.class_weight import compute_class_weight
from torch.utils.data import TensorDataset, DataLoader

from features import extract_v4_features

# ---------------- CONFIG ----------------
SEED = 42
EPOCHS = 150
BATCH_SIZE = 64
LR = 0.0007
PATIENCE = 25

TRAIN_CSV = "data/processed/v5_combined_train.csv"
TEST_CSV = "data/processed/test_landmarks.csv"

OUT = Path("models/v7_hybrid_experiment")
REPORT = Path("reports/v7_hybrid_experiment")
OUT.mkdir(parents=True, exist_ok=True)
REPORT.mkdir(parents=True, exist_ok=True)

random.seed(SEED)
np.random.seed(SEED)
torch.manual_seed(SEED)

if torch.cuda.is_available():
    torch.cuda.manual_seed_all(SEED)

DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
print("Device:", DEVICE)

# ---------------- GRAPH ----------------
EDGES = [
    (0,1),(1,2),(2,3),(3,4),
    (0,5),(5,6),(6,7),(7,8),
    (5,9),(9,10),(10,11),(11,12),
    (9,13),(13,14),(14,15),(15,16),
    (13,17),(17,18),(18,19),(19,20),
    (0,17)
]

A = np.eye(21, dtype=np.float32)
for i, j in EDGES:
    A[i,j] = A[j,i] = 1

degree = A.sum(axis=1)
D = np.diag(1 / np.sqrt(degree))
ADJ = torch.tensor(D @ A @ D, dtype=torch.float32, device=DEVICE)

# ---------------- MODEL ----------------
class GraphConv(nn.Module):
    def __init__(self, in_dim, out_dim):
        super().__init__()
        self.linear = nn.Linear(in_dim, out_dim)
        self.norm = nn.LayerNorm(out_dim)

    def forward(self, x):
        x = torch.matmul(ADJ, x)
        return F.relu(self.norm(self.linear(x)))


class HybridMudraNet(nn.Module):
    def __init__(self, num_classes):
        super().__init__()

        # Branch 1: hand landmark graph
        self.gcn1 = GraphConv(3, 64)
        self.gcn2 = GraphConv(64, 96)
        self.gcn3 = GraphConv(96, 128)

        self.graph_projection = nn.Sequential(
            nn.Linear(256, 128),
            nn.ReLU(),
            nn.Dropout(0.25)
        )

        # Branch 2: 98 geometric features
        self.geometry_branch = nn.Sequential(
            nn.Linear(98, 128),
            nn.BatchNorm1d(128),
            nn.ReLU(),
            nn.Dropout(0.25),
            nn.Linear(128, 96),
            nn.ReLU()
        )

        # Feature fusion
        self.classifier = nn.Sequential(
            nn.Linear(224, 160),
            nn.BatchNorm1d(160),
            nn.ReLU(),
            nn.Dropout(0.35),
            nn.Linear(160, 96),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(96, num_classes)
        )

    def forward(self, landmarks, geometry):
        x = self.gcn1(landmarks)
        x = self.gcn2(x)
        x = self.gcn3(x)

        mean_pool = x.mean(dim=1)
        max_pool = x.max(dim=1).values

        graph_features = self.graph_projection(
            torch.cat([mean_pool, max_pool], dim=1)
        )

        geometric_features = self.geometry_branch(geometry)

        fused = torch.cat(
            [graph_features, geometric_features], dim=1
        )

        return self.classifier(fused)


# ---------------- DATA ----------------
LANDMARK_COLS = [
    f"{axis}{i}"
    for i in range(1, 22)
    for axis in ("x", "y", "z")
]


def load_data(path):
    df = pd.read_csv(path)

    df = df[
        df["landmark_detected"].astype(str).str.lower()
        .isin(["true", "1"])
    ].copy()

    df = df.dropna(subset=LANDMARK_COLS + ["class_name"])

    X = df[LANDMARK_COLS].to_numpy(
        dtype=np.float32
    ).reshape(-1, 21, 3)

    # Exactly the V5 98-feature configuration
    G = np.stack([
        extract_v4_features(sample, "angles_distances")
        for sample in X
    ]).astype(np.float32)

    y = df["class_name"].astype(str).to_numpy()

    return X, G, y


print("Loading training data...")
X, G, y = load_data(TRAIN_CSV)

print("Loading test data...")
X_test, G_test, y_test_names = load_data(TEST_CSV)

encoder = LabelEncoder()
y = encoder.fit_transform(y)

mapping = {name: i for i, name in enumerate(encoder.classes_)}
unknown = sorted(set(y_test_names) - set(mapping))
if unknown:
    raise ValueError(f"Unknown test classes: {unknown}")

y_test = np.array([mapping[name] for name in y_test_names])

print("Training samples:", len(X))
print("Test samples:", len(X_test))
print("Geometric feature dimensions:", G.shape[1])
print("Classes:", len(encoder.classes_))

assert G.shape[1] == 98, f"Expected 98 features, got {G.shape[1]}"

# ---------------- VALIDATION SPLIT ----------------
X_train, X_val, G_train, G_val, y_train, y_val = train_test_split(
    X, G, y,
    test_size=0.20,
    random_state=SEED,
    stratify=y
)

# Fit scaler only on training split
scaler = StandardScaler()
G_train = scaler.fit_transform(G_train).astype(np.float32)
G_val = scaler.transform(G_val).astype(np.float32)
G_test_scaled = scaler.transform(G_test).astype(np.float32)

classes = np.unique(y_train)
weights = compute_class_weight(
    class_weight="balanced",
    classes=classes,
    y=y_train
)
class_weights = torch.tensor(
    weights, dtype=torch.float32, device=DEVICE
)

def make_loader(x, g, labels, shuffle=False):
    ds = TensorDataset(
        torch.tensor(x, dtype=torch.float32),
        torch.tensor(g, dtype=torch.float32),
        torch.tensor(labels, dtype=torch.long)
    )
    return DataLoader(
        ds, batch_size=BATCH_SIZE, shuffle=shuffle
    )

train_loader = make_loader(X_train, G_train, y_train, True)
val_loader = make_loader(X_val, G_val, y_val)
test_loader = make_loader(X_test, G_test_scaled, y_test)

# ---------------- TRAIN ----------------
model = HybridMudraNet(len(encoder.classes_)).to(DEVICE)

optimizer = torch.optim.AdamW(
    model.parameters(),
    lr=LR,
    weight_decay=1e-4
)

scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
    optimizer, mode="max", factor=0.5, patience=7
)

criterion = nn.CrossEntropyLoss(weight=class_weights)

best_f1 = -1
best_state = None
best_epoch = 0
wait = 0
history = []

print("\nStarting V7 Hybrid GCN + Geometry training...")

for epoch in range(1, EPOCHS + 1):
    model.train()
    total_loss = 0

    for xb, gb, yb in train_loader:
        xb, gb, yb = xb.to(DEVICE), gb.to(DEVICE), yb.to(DEVICE)

        optimizer.zero_grad()
        logits = model(xb, gb)
        loss = criterion(logits, yb)
        loss.backward()

        torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
        optimizer.step()
        total_loss += loss.item()

    model.eval()
    predictions, actual = [], []

    with torch.no_grad():
        for xb, gb, yb in val_loader:
            logits = model(xb.to(DEVICE), gb.to(DEVICE))
            predictions.extend(logits.argmax(1).cpu().numpy())
            actual.extend(yb.numpy())

    val_f1 = f1_score(actual, predictions, average="macro")
    val_acc = accuracy_score(actual, predictions)
    avg_loss = total_loss / len(train_loader)

    scheduler.step(val_f1)

    history.append({
        "epoch": epoch,
        "loss": avg_loss,
        "val_accuracy": val_acc,
        "val_macro_f1": val_f1
    })

    print(
        f"Epoch {epoch:03d}/{EPOCHS} | "
        f"Loss: {avg_loss:.4f} | "
        f"Val Acc: {val_acc*100:.2f}% | "
        f"Val Macro F1: {val_f1:.4f}"
    )

    if val_f1 > best_f1:
        best_f1 = val_f1
        best_epoch = epoch
        best_state = copy.deepcopy(model.state_dict())
        wait = 0
    else:
        wait += 1

    if wait >= PATIENCE:
        print("Early stopping.")
        break

# ---------------- TEST ----------------
if best_state is None:
    raise RuntimeError("Training did not produce a valid model.")

model.load_state_dict(best_state)
model.eval()

predictions, actual = [], []

with torch.no_grad():
    for xb, gb, yb in test_loader:
        logits = model(xb.to(DEVICE), gb.to(DEVICE))
        predictions.extend(logits.argmax(1).cpu().numpy())
        actual.extend(yb.numpy())

test_acc = accuracy_score(actual, predictions)
test_f1 = f1_score(actual, predictions, average="macro")

print("\n========== V7 HYBRID RESULTS ==========")
print("Best epoch:", best_epoch)
print(f"Validation Macro F1: {best_f1:.4f}")
print(f"Test Accuracy: {test_acc*100:.2f}%")
print(f"Test Macro F1: {test_f1:.4f}")
print("\nPer-class results:")
report = classification_report(
    actual,
    predictions,
    labels=np.arange(len(encoder.classes_)),
    target_names=encoder.classes_,
    zero_division=0
)
print(report)

# ---------------- SAVE ----------------
torch.save({
    "model_state_dict": best_state,
    "num_classes": len(encoder.classes_),
    "class_names": encoder.classes_.tolist(),
    "best_epoch": best_epoch
}, OUT / "v7_hybrid_model.pth")

joblib.dump(scaler, OUT / "v7_geometry_scaler.joblib")
joblib.dump(encoder, OUT / "v7_label_encoder.joblib")

pd.DataFrame(history).to_csv(
    REPORT / "training_history.csv", index=False
)

(REPORT / "classification_report.txt").write_text(report, encoding="utf-8")

pd.DataFrame([{
    "model": "V7_Hybrid_GCN_Geometry",
    "best_epoch": best_epoch,
    "validation_macro_f1": best_f1,
    "test_accuracy": test_acc,
    "test_macro_f1": test_f1,
    "test_samples": len(actual)
}]).to_csv(REPORT / "v7_summary.csv", index=False)

print("\nModel saved:", OUT / "v7_hybrid_model.pth")
print("Reports saved:", REPORT)
