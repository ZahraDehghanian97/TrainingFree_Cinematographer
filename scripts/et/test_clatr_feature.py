"""Checks evaluate_clatr's trajectory feature against DIRECTOR's own TrajectoryDataset.get_feature.

Needs a DIRECTOR clone and the E.T. venv (torch, evo, torchtyping, pyyaml):
    DIRECTOR=/media/external20/arian_fathi/work/et/DIRECTOR $PY_ET scripts/et/test_clatr_feature.py
"""

import os
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluate_clatr as ec  # noqa: E402

DIRECTOR = os.environ.get("DIRECTOR")


@unittest.skipUnless(DIRECTOR, "set DIRECTOR to a DIRECTOR clone")
class FeatureMatchesDirector(unittest.TestCase):
    def test_same_as_get_feature(self):
        import torch
        from scipy.spatial.transform import Rotation
        sys.path.insert(0, DIRECTOR)
        from src.datasets.modalities.trajectory_dataset import TrajectoryDataset
        std, velocity = ec.load_standardization(DIRECTOR)
        ds = TrajectoryDataset.__new__(TrajectoryDataset)
        ds.velocity, ds.standardize = velocity, True
        ds.norm_mean, ds.norm_std = torch.tensor(std["norm_mean"]), torch.tensor(std["norm_std"])
        ds.shift_mean, ds.shift_std = torch.tensor(std["shift_mean"]), torch.tensor(std["shift_std"])
        frames = 40
        c2w = np.tile(np.eye(4), (frames, 1, 1))
        c2w[:, :3, :3] = Rotation.random(frames, random_state=0).as_matrix()
        c2w[:, :3, 3] = np.random.default_rng(0).normal(size=(frames, 3)).cumsum(0) * 0.05
        theirs = ds.get_feature(torch.tensor(c2w, dtype=torch.float32)).numpy()
        ours = ec.trajectory_feature(c2w, std, velocity)
        np.testing.assert_allclose(ours, theirs, atol=1e-4)


if __name__ == "__main__":
    unittest.main()
