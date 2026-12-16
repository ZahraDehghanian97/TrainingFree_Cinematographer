"""Shared E.T. <-> scene conversions (pure functions, no I/O beyond reading one sample).

E.T. world (the dataset's `traj/` and `char/` files):
  - OpenCV axes (x right, y down, z forward), metres, re-centred so the character
    starts at the origin; 25 fps (DIRECTOR's metric code)
  - `traj/<id>.txt`: one camera-to-world 3x4 pose per line (KITTI layout)
  - `char/<id>.npy`: the character's hip centre per frame, shape (frames, 3)

Our scene world (environment JSON, trajectory.json):
  - +Y up, camera looking down -Z, metres, floor at y = 0
  - camera rotation = camera-to-world with OUR camera axes (x right, y up, -z forward)

Mapping, with F = diag(1, -1, -1) and c = the floor's y in E.T. coordinates:
  point:    p_scene = F p_et + (0, c, 0)          p_et = F (p_scene - (0, c, 0))
  rotation: R_scene = F R_et F                     R_et = F R_scene F
The first F turns E.T.'s world into ours; the second renames the camera's own axes
from OpenCV (y down, +z forward) to ours (y up, -z forward). F is its own inverse.
"""

from pathlib import Path

import numpy as np

FPS = 25.0
F = np.diag([1.0, -1.0, -1.0])
HIP_HEIGHT = 0.93            # standing hip-centre height above the floor (m)
BOX_SIZE = (0.5, 1.75, 0.3)  # human box: width, height, depth (m), the 1.75 m adult our scenes assume
BOX_DROP = HIP_HEIGHT - BOX_SIZE[1] / 2   # box centre sits this far below the hip (0.055 m)
HEAD_TOP_ABOVE_HIP = BOX_SIZE[1] - HIP_HEIGHT   # top of the head, 0.82 m above the hip

# Subject boxes for a pinned start, largest first. Every box hangs from the top of the head,
# so "feet out of frame" becomes waist-up instead of a full body the opening frame cuts off.
SUBJECT_TIERS = (
    ("full", (0.5, 1.75, 0.3)),
    ("waist-up", (0.5, 1.00, 0.3)),
    ("head-shoulders", (0.5, 0.60, 0.3)),
    ("head", (0.25, 0.30, 0.3)),
)


def load_sample(et_dir, sample_id):
    et = Path(et_dir)
    traj = np.loadtxt(et / "traj" / f"{sample_id}.txt", ndmin=2).reshape(-1, 3, 4)
    char = np.load(et / "char" / f"{sample_id}.npy").astype(float)
    intr = np.load(et / "intrinsics" / f"{sample_id}.npy").astype(float)
    if len(traj) != len(char):
        raise ValueError(f"{sample_id}: {len(traj)} camera frames but {len(char)} character frames")
    caption = (et / "caption" / f"{sample_id}.txt").read_text(encoding="utf-8").strip()
    caption_cam = (et / "caption_cam" / f"{sample_id}.txt").read_text(encoding="utf-8").strip()
    return {"id": sample_id, "traj": traj, "char": char, "intrinsics": intr,
            "caption": caption, "caption_cam": caption_cam}


def floor_offset(char_et):
    """c: the floor's y in E.T. coordinates (y points down, so the floor is below = larger y)."""
    return float(np.median(char_et[:, 1])) + HIP_HEIGHT


def points_et_to_scene(p_et, c):
    p = np.atleast_2d(np.asarray(p_et, float)) @ F.T
    p[:, 1] += c
    return p


def points_scene_to_et(p_scene, c):
    p = np.atleast_2d(np.asarray(p_scene, float)).copy()
    p[:, 1] -= c
    return p @ F.T


def rotations_et_to_scene(R_et):
    return np.einsum("ij,fjk,kl->fil", F, np.asarray(R_et, float), F)


rotations_scene_to_et = rotations_et_to_scene   # same formula: F is its own inverse


def fov_y_degrees(intrinsics):
    """Vertical field of view from (fx, fy, cx, cy); the image is 2*cx by 2*cy pixels."""
    fy, cy = float(intrinsics[1]), float(intrinsics[3])
    return float(np.degrees(2 * np.arctan(cy / fy)))


def box_drop(size):
    """How far below the hip the centre of a head-anchored box of this size sits (negative = above)."""
    return size[1] / 2 - HEAD_TOP_ABOVE_HIP


def subject_box_centres(char_et, c, drop=BOX_DROP):
    centres = points_et_to_scene(char_et, c)
    centres[:, 1] -= drop
    return centres


def box_corners_et(hip_et, size=BOX_SIZE, drop=BOX_DROP):
    """The 8 corners of a box around one hip point, in E.T. coordinates (y points down)."""
    centre = np.asarray(hip_et, float) + np.array([0.0, drop, 0.0])
    signs = np.array([[sx, sy, sz] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)], float)
    return centre + signs * np.asarray(size, float) / 2


def project_et(c2w_et, points_et, intrinsics):
    """Pixels (u, v) and depth of E.T. points in an E.T. camera (OpenCV: +z forward, v grows downward)."""
    cam = (np.asarray(c2w_et)[:3, :3].T @ (np.atleast_2d(points_et) - np.asarray(c2w_et)[:3, 3]).T).T
    fx, fy, cx, cy = (float(v) for v in intrinsics)
    with np.errstate(divide="ignore", invalid="ignore"):
        u = fx * cam[:, 0] / cam[:, 2] + cx
        v = fy * cam[:, 1] / cam[:, 2] + cy
    return u, v, cam[:, 2]


def box_in_frame(c2w_et, hip_et, intrinsics, size=BOX_SIZE, drop=BOX_DROP, min_depth=0.05):
    """True when every corner of the box is in front of the camera and inside the image."""
    u, v, z = project_et(c2w_et, box_corners_et(hip_et, size, drop), intrinsics)
    w, h = 2 * float(intrinsics[2]), 2 * float(intrinsics[3])
    return bool((z > min_depth).all() and (u >= 0).all() and (u <= w).all() and (v >= 0).all() and (v <= h).all())


HEAD_CENTRE_ABOVE_HIP = 0.70   # centre of the head above the hip (m); E.T. has only the hip


def point_in_frame(c2w_et, point_et, intrinsics, min_depth=0.05):
    u, v, z = project_et(c2w_et, point_et, intrinsics)
    return bool(z[0] > min_depth and 0 <= u[0] <= 2 * float(intrinsics[2]) and 0 <= v[0] <= 2 * float(intrinsics[3]))


def head_and_hip_in_frame(c2w_et, hip_et, intrinsics):
    """(head centre in frame, hip in frame) for one camera; E.T. is y-down, so the head is at -y."""
    head = np.asarray(hip_et, float) + np.array([0.0, -HEAD_CENTRE_ABOVE_HIP, 0.0])
    return point_in_frame(c2w_et, head, intrinsics), point_in_frame(c2w_et, hip_et, intrinsics)


def choose_subject_box(c2w_et, hip_et, intrinsics):
    """The subject box for a pinned start: (tier, size, drop), or None when the opening camera shows
    the character not at all (neither the head centre nor the hip in frame).

    The largest head-anchored box E.T.'s opening frame shows whole wins. Tighter than all of them
    (a face cut by the frame edge, very common in film close-ups) but the head or hip still in
    frame: the head box anyway, as "head-cropped"; whole-box fit is too strict a test of
    "the character is in the shot"."""
    for tier, size in SUBJECT_TIERS:
        drop = box_drop(size)
        if box_in_frame(c2w_et, hip_et, intrinsics, size, drop):
            return tier, size, drop
    if any(head_and_hip_in_frame(c2w_et, hip_et, intrinsics)):
        size = SUBJECT_TIERS[-1][1]
        return "head-cropped", size, box_drop(size)
    return None


def kitti_lines(c2w):
    """3x4 poses -> KITTI text lines (12 numbers each)."""
    return "\n".join(" ".join(f"{v:.6e}" for v in pose.reshape(-1)) for pose in np.asarray(c2w)[:, :3, :4]) + "\n"
