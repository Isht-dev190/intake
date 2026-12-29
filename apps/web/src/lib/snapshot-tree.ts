/**
 * Whether a snapshot's source tree held changes that matter (follow-up 840).
 *
 * `source.tree_dirty` keeps its old meaning: any change, untracked files included. Since
 * follow-up 523 the exporter also writes `source.working_tree`, read the recorders' way: tracked
 * changes, or untracked files that are not recorder records (`docs/runs`, `docs/incidents`). A
 * snapshot made beside an untracked run record is not "with uncommitted changes". Older
 * snapshots have no `working_tree`, so their `tree_dirty` is all there is.
 */
export type SnapshotWorkingTree = { verified: boolean; dirty: boolean };

export type SnapshotSource = {
  commit: string;
  tree_dirty: boolean;
  working_tree?: SnapshotWorkingTree;
};

export function sourceTreeDirty(source: SnapshotSource): boolean {
  const tree = source.working_tree;
  if (tree && tree.verified) return tree.dirty;
  return source.tree_dirty;
}

/** A `working_tree` block is either absent or holds both booleans; anything else is refused. */
export function isWorkingTree(value: unknown): value is SnapshotWorkingTree {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const tree = value as Record<string, unknown>;
  return typeof tree.verified === "boolean" && typeof tree.dirty === "boolean";
}
