import type { Quat, Vec3 } from "../../types/environment";
import type { WorldAabbV1 } from "../../types/environment-spatial";
import {
  add3,
  conjugateQuat,
  rotate3,
  scale3,
} from "../shared/math";

export interface ScreenProjection {
  x: number;
  y: number;
  depth: number;
  visible: boolean;
}

export interface ScreenBounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
  centerX: number;
  centerY: number;
  width: number;
  height: number;
  behindCamera: boolean;
}

/** Use the authored pinhole lens over its full supported angular domain. */
function projectionTangent(fovYDegrees: number, aspectRatio: number): number {
  if (!Number.isFinite(fovYDegrees) || fovYDegrees <= 0 || fovYDegrees >= 180) {
    throw new Error("Projection FOV must be finite and strictly between 0 and 180 degrees");
  }
  if (!Number.isFinite(aspectRatio) || aspectRatio <= 0) {
    throw new Error("Projection aspect ratio must be finite and positive");
  }
  const tangent = Math.tan(fovYDegrees * Math.PI / 360);
  if (tangent === 0) throw new Error("Projection FOV is too small to represent numerically");
  return tangent;
}

export function aabbCorners(box: WorldAabbV1): Vec3[] {
  const result: Vec3[] = [];
  for (const x of [box.min[0], box.max[0]]) {
    for (const y of [box.min[1], box.max[1]]) {
      for (const z of [box.min[2], box.max[2]]) result.push([x, y, z]);
    }
  }
  return result;
}

/**
 * How far a box lies outside the camera's view, as an angle: for each corner, how many radians its direction lies
 * beyond the lens's half-angle (horizontally and vertically), divided by the lens's full angle on that axis, so
 * 1 = one frame width/height, as the screen overflow it replaces. The worst corner counts.
 *
 * Unlike overflow in screen coordinates it stays finite and keeps growing all the way round: a box close in front
 * (at most about 90 degrees off-axis) can never cost more than one beside the camera, and one beside never more
 * than one behind. Screen overflow grows without limit as the camera nears a box and has no measure behind the
 * camera, which made flying past a subject cheaper than stopping close in front of it.
 */
export function angularFrameOverflow(
  box: WorldAabbV1,
  cameraPosition: Vec3,
  cameraRotation: Quat,
  fovYDegrees: number,
  aspectRatio: number,
): number {
  const tangent = projectionTangent(fovYDegrees, aspectRatio);
  const halfVertical = Math.atan(tangent);
  const halfHorizontal = Math.atan(tangent * aspectRatio);
  const inverse = conjugateQuat(cameraRotation);
  let worst = 0;
  for (const corner of aabbCorners(box)) {
    const local = rotate3(add3(corner, scale3(cameraPosition, -1)), inverse);
    const depth = -local[2];
    // atan2 against the forward depth: 0 on the axis, 90 degrees beside the camera, 180 degrees straight behind.
    const horizontal = Math.abs(Math.atan2(local[0], depth));
    const vertical = Math.abs(Math.atan2(local[1], depth));
    worst = Math.max(worst,
      (horizontal - halfHorizontal) / (2 * halfHorizontal),
      (vertical - halfVertical) / (2 * halfVertical));
  }
  return Math.max(0, worst);
}

export function projectWorldPoint(
  point: Vec3,
  cameraPosition: Vec3,
  cameraRotation: Quat,
  fovYDegrees: number,
  aspectRatio: number,
): ScreenProjection {
  const local = rotate3(add3(point, scale3(cameraPosition, -1)), conjugateQuat(cameraRotation));
  const depth = -local[2];
  const tangent = projectionTangent(fovYDegrees, aspectRatio);
  if (depth <= 1e-6) {
    return { x: 0.5, y: 0.5, depth, visible: false };
  }
  const normalizedX = local[0] / (depth * tangent * aspectRatio);
  const normalizedY = local[1] / (depth * tangent);
  return {
    x: 0.5 + normalizedX / 2,
    y: 0.5 - normalizedY / 2,
    depth,
    visible: true,
  };
}

export function projectWorldBox(
  box: WorldAabbV1,
  cameraPosition: Vec3,
  cameraRotation: Quat,
  fovYDegrees: number,
  aspectRatio: number,
  nearPlane = 1e-6,
): ScreenBounds {
  if (!Number.isFinite(nearPlane) || nearPlane <= 0) throw new Error("Projection near plane must be positive");
  const tangent = projectionTangent(fovYDegrees, aspectRatio);
  const corners = aabbCorners(box).map((corner) => rotate3(
    add3(corner, scale3(cameraPosition, -1)), conjugateQuat(cameraRotation),
  ));
  // The clipped polyhedron's vertices are retained corners and intersections
  // of its twelve edges with the near plane. Dropping rear corners alone
  // underestimates the projected extent when an edge crosses the camera plane.
  const clipped = corners.filter((corner) => -corner[2] >= nearPlane);
  for (let index = 0; index < corners.length; index += 1) {
    for (const bit of [1, 2, 4]) {
      const other = index ^ bit;
      if (other <= index) continue;
      const from = corners[index]!, to = corners[other]!;
      const fromDepth = -from[2], toDepth = -to[2];
      if ((fromDepth < nearPlane) === (toDepth < nearPlane)) continue;
      const alpha = (nearPlane - fromDepth) / (toDepth - fromDepth);
      clipped.push([
        from[0] + alpha * (to[0] - from[0]),
        from[1] + alpha * (to[1] - from[1]),
        -nearPlane,
      ]);
    }
  }
  const visiblePoints = clipped.map(([x, y, z]) => ({
    x: 0.5 + x / (-2 * z * tangent * aspectRatio),
    y: 0.5 - y / (-2 * z * tangent),
  }));
  if (visiblePoints.length === 0) {
    return {
      minX: 0.5,
      maxX: 0.5,
      minY: 0.5,
      maxY: 0.5,
      centerX: 0.5,
      centerY: 0.5,
      width: 0,
      height: 0,
      behindCamera: true,
    };
  }
  const minX = Math.min(...visiblePoints.map((point) => point.x));
  const maxX = Math.max(...visiblePoints.map((point) => point.x));
  const minY = Math.min(...visiblePoints.map((point) => point.y));
  const maxY = Math.max(...visiblePoints.map((point) => point.y));
  return {
    minX,
    maxX,
    minY,
    maxY,
    centerX: (minX + maxX) / 2,
    centerY: (minY + maxY) / 2,
    width: maxX - minX,
    height: maxY - minY,
    behindCamera: corners.some((corner) => -corner[2] < nearPlane),
  };
}
