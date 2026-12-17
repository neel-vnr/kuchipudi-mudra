"""V7 hybrid model: hand-landmark GCN + 98 geometric features (PyTorch).

Architecture and preprocessing mirror src/train_v7_hybrid.py exactly:

  * Branch 1: three graph-convolution layers over the 21 MediaPipe landmarks
    (3 -> 64 -> 96 -> 128), with symmetric-normalised adjacency, followed by
    mean+max pooling and a 256 -> 128 projection.
  * Branch 2: 98 geometric features (features.extract_v4_features with
    feature_config="angles_distances"), standardised with the saved scaler,
    passed through a 98 -> 128 -> 96 MLP.
  * Fusion: concat(128, 96) -> 224 -> 160 -> 96 -> num_classes.

Inference runs on CPU. The bundle exposes `classes_` and `predict_proba(...)`
so MudraRecognitionEngine can treat it like the scikit-learn models.
"""

from __future__ import annotations

from typing import List, Tuple

import joblib
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

EDGES = [
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16),
    (13, 17), (17, 18), (18, 19), (19, 20),
    (0, 17),
]

_A = np.eye(21, dtype=np.float32)
for _i, _j in EDGES:
    _A[_i, _j] = _A[_j, _i] = 1.0
_degree = _A.sum(axis=1)
_D = np.diag(1.0 / np.sqrt(_degree))
ADJ = torch.tensor(_D @ _A @ _D, dtype=torch.float32)


class GraphConv(nn.Module):
    def __init__(self, in_dim: int, out_dim: int) -> None:
        super().__init__()
        self.linear = nn.Linear(in_dim, out_dim)
        self.norm = nn.LayerNorm(out_dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = torch.matmul(ADJ, x)
        return F.relu(self.norm(self.linear(x)))


class HybridMudraNet(nn.Module):
    def __init__(self, num_classes: int) -> None:
        super().__init__()
        self.gcn1 = GraphConv(3, 64)
        self.gcn2 = GraphConv(64, 96)
        self.gcn3 = GraphConv(96, 128)

        self.graph_projection = nn.Sequential(
            nn.Linear(256, 128),
            nn.ReLU(),
            nn.Dropout(0.25),
        )

        self.geometry_branch = nn.Sequential(
            nn.Linear(98, 128),
            nn.BatchNorm1d(128),
            nn.ReLU(),
            nn.Dropout(0.25),
            nn.Linear(128, 96),
            nn.ReLU(),
        )

        self.classifier = nn.Sequential(
            nn.Linear(224, 160),
            nn.BatchNorm1d(160),
            nn.ReLU(),
            nn.Dropout(0.35),
            nn.Linear(160, 96),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(96, num_classes),
        )

    def forward(self, landmarks: torch.Tensor, geometry: torch.Tensor) -> torch.Tensor:
        x = self.gcn1(landmarks)
        x = self.gcn2(x)
        x = self.gcn3(x)

        mean_pool = x.mean(dim=1)
        max_pool = x.max(dim=1).values
        graph_features = self.graph_projection(torch.cat([mean_pool, max_pool], dim=1))
        geometric_features = self.geometry_branch(geometry)

        fused = torch.cat([graph_features, geometric_features], dim=1)
        return self.classifier(fused)


class V7HybridBundle:
    """Loaded V7 checkpoint plus its geometry scaler and label encoder."""

    def __init__(self, model_path: str, scaler_path: str, encoder_path: str) -> None:
        checkpoint = torch.load(model_path, map_location="cpu")
        state = checkpoint.get("model_state_dict", checkpoint)
        class_names = checkpoint.get("class_names")

        self.scaler = joblib.load(scaler_path)
        self.encoder = joblib.load(encoder_path)
        self.classes_: List[str] = (
            [str(c) for c in class_names] if class_names is not None
            else [str(c) for c in self.encoder.classes_]
        )

        num_classes = int(checkpoint.get("num_classes", len(self.classes_)))
        self.model = HybridMudraNet(num_classes)
        self.model.load_state_dict(state)
        self.model.eval()
        torch.set_num_threads(max(1, min(4, torch.get_num_threads())))

    def _prepare_inputs(self, landmarks: np.ndarray, geometry: np.ndarray) -> Tuple[torch.Tensor, torch.Tensor]:
        pts = np.asarray(landmarks, dtype=np.float32)
        if pts.ndim == 2:
            pts = pts[None, ...]                      # (1, 21, 3)
        geom = np.asarray(geometry, dtype=np.float32).reshape(1, -1)
        geom = self.scaler.transform(geom).astype(np.float32)
        return (
            torch.from_numpy(np.ascontiguousarray(pts)),
            torch.from_numpy(np.ascontiguousarray(geom)),
        )

    @torch.no_grad()
    def predict_proba(self, landmarks: np.ndarray, geometry: np.ndarray) -> np.ndarray:
        x, g = self._prepare_inputs(landmarks, geometry)
        logits = self.model(x, g)
        return torch.softmax(logits, dim=1).numpy()[0]
