"""部门闭包纯关系代数预言机与随机 60 步属性单测（INV-1）。"""

import random
from collections.abc import Mapping
from uuid import UUID, uuid4

import pytest

from app.modules.org.schemas import DepartmentTreeNode
from app.modules.org.service import (
    DepartmentSnapshot,
    assemble_department_tree,
    assemble_selectable_department_forest,
)

type ClosureTriplet = tuple[UUID, UUID, int]


def recompute_closure_from_parents(parent_by_id: Mapping[UUID, UUID | None]) -> set[ClosureTriplet]:
    """独立全量重算预言机：仅从 {dept_id: parent_id} 沿父指针上溯求完整祖先闭包与深度。"""
    roots = [dept_id for dept_id, parent_id in parent_by_id.items() if parent_id is None]
    if parent_by_id and len(roots) != 1:
        raise ValueError(f"单根部门树约束被破坏：发现 {len(roots)} 个根节点")

    expected: set[ClosureTriplet] = set()
    for desc_id in parent_by_id:
        visited: set[UUID] = set()
        current: UUID | None = desc_id
        depth = 0
        while current is not None:
            if current in visited:
                raise ValueError(f"检测到部门父指针成环：{desc_id}")
            if current not in parent_by_id:
                raise ValueError(f"检测到悬挂上级部门：{current}")
            visited.add(current)
            expected.add((current, desc_id, depth))
            current = parent_by_id[current]
            depth += 1
    return expected


def apply_incremental_closure_create(
    closure: set[ClosureTriplet],
    *,
    parent_id: UUID,
    new_id: UUID,
) -> set[ClosureTriplet]:
    """与 service.create_department SQL 完全同构的增量闭包插入。"""
    inserted = {(anc, new_id, depth + 1) for anc, desc, depth in closure if desc == parent_id}
    inserted.add((new_id, new_id, 0))
    if closure & inserted:
        raise AssertionError("新增部门闭包出现主键冲突")
    return closure | inserted


def apply_incremental_closure_move(
    closure: set[ClosureTriplet],
    *,
    dept_id: UUID,
    new_parent_id: UUID,
) -> set[ClosureTriplet]:
    """与 service.move_department SQL 完全同构的子树解绑与重挂闭包重算。"""
    if any(anc == dept_id and desc == new_parent_id for anc, desc, _ in closure):
        raise ValueError("不能将部门移动到其自身或下级部门下")

    subtree_ids = {desc for anc, desc, _ in closure if anc == dept_id}
    kept = {(anc, desc, depth) for anc, desc, depth in closure if not (desc in subtree_ids and anc not in subtree_ids)}
    ancestors_of_new_parent = [(anc, depth) for anc, desc, depth in kept if desc == new_parent_id]
    internal_subtree = [(desc, depth) for anc, desc, depth in kept if anc == dept_id]

    reattached: set[ClosureTriplet] = set()
    for anc_id, anc_depth in ancestors_of_new_parent:
        for desc_id, sub_depth in internal_subtree:
            triplet = (anc_id, desc_id, anc_depth + sub_depth + 1)
            if triplet in kept or triplet in reattached:
                raise AssertionError(f"移动部门闭包重算产生重复键：{triplet}")
            reattached.add(triplet)
    return kept | reattached


def apply_incremental_closure_delete_leaf(
    closure: set[ClosureTriplet],
    *,
    dept_id: UUID,
) -> set[ClosureTriplet]:
    """与 service.delete_department SQL 完全同构的叶子节点闭包清理。"""
    descendants = {desc for anc, desc, _ in closure if anc == dept_id}
    if descendants != {dept_id}:
        raise ValueError("非叶子部门不可直接删除闭包")
    return {(anc, desc, depth) for anc, desc, depth in closure if desc != dept_id}


def _deterministic_uuid(rng: random.Random) -> UUID:
    return UUID(int=rng.getrandbits(128), version=4)


def _assert_tree_order_and_coverage(
    root_node: DepartmentTreeNode,
    expected_ids: set[UUID],
) -> None:
    seen: list[UUID] = []

    def _walk(node: DepartmentTreeNode) -> None:
        seen.append(node.department_id)
        child_keys = [(child.sort_order, child.name, child.department_id) for child in node.children]
        assert child_keys == sorted(child_keys), f"同级子部门未按 (sort_order, name, id) 升序排列：{child_keys}"
        for child in node.children:
            _walk(child)

    _walk(root_node)
    assert len(seen) == len(set(seen)), "部门树出现重复节点"
    assert set(seen) == expected_ids


@pytest.mark.parametrize("seed", [20261205, 7, 42, 99, 314159])
def test_inv1_seeded_random_60_op_closure_oracle_and_tree_assembly(seed: int) -> None:
    """INV-1：随机 60 步新增 / 移动（含子树与非法环拦截）/ 删除序列中每一步增量闭包恒等于全量重算。"""
    rng = random.Random(seed)
    root_id = _deterministic_uuid(rng)
    parent_by_id: dict[UUID, UUID | None] = {root_id: None}
    meta_by_id: dict[UUID, tuple[str, int]] = {root_id: ("根部门", 0)}
    closure: set[ClosureTriplet] = {(root_id, root_id, 0)}

    valid_mutations = 0
    for step in range(60):
        all_ids = list(parent_by_id)
        non_root_ids = [did for did in all_ids if did != root_id]
        leaf_ids = [did for did in non_root_ids if not any(pid == did for pid in parent_by_id.values())]

        # 前 12 步侧重生长多层树，后续混合新增、子树移动（含非法移动尝试）与叶子删除
        if step < 12 or not non_root_ids:
            op = "create"
        else:
            choices = ["create", "move", "move"]
            if leaf_ids and len(all_ids) > 4:
                choices.append("delete")
            op = rng.choice(choices)

        if op == "create":
            parent_id = rng.choice(all_ids)
            new_id = _deterministic_uuid(rng)
            sort_order = rng.randint(-5, 25)
            name = f"部门_{step}_{rng.randint(1, 5)}"
            parent_by_id[new_id] = parent_id
            meta_by_id[new_id] = (name, sort_order)
            closure = apply_incremental_closure_create(closure, parent_id=parent_id, new_id=new_id)
            valid_mutations += 1
        elif op == "move":
            dept_id = rng.choice(non_root_ids)
            candidate_parent = rng.choice(all_ids)
            expected_subtree = {
                cand
                for cand in all_ids
                if any(anc == dept_id and desc == cand for anc, desc, _ in recompute_closure_from_parents(parent_by_id))
            }
            if candidate_parent in expected_subtree:
                with pytest.raises(ValueError, match="不能将部门移动到其自身或下级部门下"):
                    apply_incremental_closure_move(closure, dept_id=dept_id, new_parent_id=candidate_parent)
            elif candidate_parent != parent_by_id[dept_id]:
                closure = apply_incremental_closure_move(closure, dept_id=dept_id, new_parent_id=candidate_parent)
                parent_by_id[dept_id] = candidate_parent
                valid_mutations += 1
        else:
            leaf_id = rng.choice(leaf_ids)
            closure = apply_incremental_closure_delete_leaf(closure, dept_id=leaf_id)
            parent_by_id.pop(leaf_id)
            meta_by_id.pop(leaf_id)
            valid_mutations += 1

        expected_closure = recompute_closure_from_parents(parent_by_id)
        assert closure == expected_closure, f"seed={seed} step={step} op={op} 增量闭包偏离全量重算"
        for anc, desc, depth in closure:
            if depth == 0:
                assert anc == desc
            else:
                assert depth > 0
                assert anc != desc

        snapshots = [
            DepartmentSnapshot(
                id=did,
                parent_id=pid,
                name=meta_by_id[did][0],
                sort_order=meta_by_id[did][1],
                dingtalk_dept_id=None,
                version=1,
            )
            for did, pid in parent_by_id.items()
        ]
        tree_root = assemble_department_tree(snapshots, {})
        _assert_tree_order_and_coverage(tree_root, set(parent_by_id))

    assert valid_mutations >= 40


def test_inv1_falsification_missing_old_ancestor_delete_is_caught_by_oracle() -> None:
    """INV-1 可证伪性校验：若移动子树时漏删旧祖先闭包行，全量重算预言机立即捕获陈旧路径。"""
    root_id, east_id, finance_id, sales_id = uuid4(), uuid4(), uuid4(), uuid4()
    parent_by_id: dict[UUID, UUID | None] = {
        root_id: None,
        east_id: root_id,
        finance_id: root_id,
        sales_id: east_id,
    }
    closure = recompute_closure_from_parents(parent_by_id)

    # 模拟漏掉 DELETE 旧祖先链接、仅追加新祖先链接的错误实现（sales_id 从 east_id 移到 finance_id）
    parent_by_id[sales_id] = finance_id
    buggy_closure = closure | {(finance_id, sales_id, 1)}

    expected = recompute_closure_from_parents(parent_by_id)
    assert buggy_closure != expected
    assert (east_id, sales_id, 1) in buggy_closure - expected


def test_assemble_selectable_department_forest_marks_ancestors_and_sorts_siblings() -> None:
    """验证可选部门森林组装：自动保留不可选祖先路径（selectable=False）并按排序键稳定排列。"""
    root_id = UUID("00000000-0000-4000-8000-000000000001")
    east_id = UUID("00000000-0000-4000-8000-000000000002")
    s2_id = UUID("00000000-0000-4000-8000-000000000003")
    s1_id = UUID("00000000-0000-4000-8000-000000000004")

    snapshots = [
        DepartmentSnapshot(id=root_id, parent_id=None, name="集团总部", sort_order=0, dingtalk_dept_id=None, version=1),
        DepartmentSnapshot(
            id=east_id, parent_id=root_id, name="华东大区", sort_order=10, dingtalk_dept_id=None, version=1
        ),
        DepartmentSnapshot(
            id=s2_id, parent_id=east_id, name="销售二部", sort_order=20, dingtalk_dept_id=None, version=1
        ),
        DepartmentSnapshot(
            id=s1_id, parent_id=east_id, name="销售一部", sort_order=10, dingtalk_dept_id=None, version=1
        ),
    ]
    forest = assemble_selectable_department_forest(snapshots, {s1_id, s2_id})
    assert len(forest) == 1
    assert forest[0].department_id == root_id
    assert forest[0].selectable is False
    assert len(forest[0].children) == 1
    east_node = forest[0].children[0]
    assert east_node.department_id == east_id
    assert east_node.selectable is False
    assert [(c.department_id, c.selectable) for c in east_node.children] == [
        (s1_id, True),
        (s2_id, True),
    ]
    assert assemble_selectable_department_forest([], {s1_id}) == []
