"""test_c448_attack_range_and_chase.py - C-448 攻击盒迟滞/最小重叠/打击数截断/避绳/迎面等怪单元测试。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.engine.attack_range import AttackParams, build_box, in_box
from src.engine.combat_fluidity import MobVelocityTracker, evaluate_chase_step
from src.engine.skill_select import choose_skill, collect, find_best_aoe_stand_x


def _mob(cx: float, cy: float, w: float = 40.0, h: float = 50.0, name: str = "mob"):
    return SimpleNamespace(
        center=(cx, cy),
        bbox=(cx - w / 2.0, cy - h / 2.0, w, h),
        name=name,
        dying=False,
    )


class TestC448AttackRangeAndChase(unittest.TestCase):
    def test_enter_inset_hold_hysteresis_and_min_overlap(self) -> None:
        p = AttackParams(
            front=150,
            back=40,
            up=100,
            down=40,
            two_way=False,
            mode="aabb",
            enter_inset_px=15.0,
            hold_hysteresis_px=15.0,
            min_overlap_px=8.0,
        )
        # 角色在 (500, 400) 朝右：
        # - 未按住入盒：ax2 = 500 + (150 - 15) = 635
        # - 按住维持盒：ax2 = 500 + (150 + 15) = 665
        # 怪中心在 655，宽 40 -> 左沿 635（仅擦边 0px），未按住不应命中，按住应维持命中
        m_edge = _mob(655.0, 380.0, w=40.0, h=40.0)
        _, hits_enter = collect([m_edge], (500.0, 400.0), "right", p, 1366, 70.0, 400.0, holding=False)
        _, hits_hold = collect([m_edge], (500.0, 400.0), "right", p, 1366, 70.0, 400.0, holding=True)
        self.assertEqual(len(hits_enter), 0)
        self.assertEqual(len(hits_hold), 1)

        # 1px 擦边测试：怪左沿 633（重叠仅 2px < min_overlap_px=8）不应命中
        box_enter = build_box((500.0, 400.0), "right", p, 1366, inset_px=15.0)
        self.assertFalse(in_box((633.0, 360.0, 40.0, 40.0), box_enter, "aabb", min_overlap_px=8.0))
        self.assertTrue(in_box((625.0, 360.0, 40.0, 40.0), box_enter, "aabb", min_overlap_px=8.0))

        # choose_skill 透传 holding_attack
        ch_enter = choose_skill(
            monsters=[m_edge], anchor=(500.0, 400.0), facing="right",
            single_params=p, single_key="q", mode="single_only", holding_attack=False,
        )
        ch_hold = choose_skill(
            monsters=[m_edge], anchor=(500.0, 400.0), facing="right",
            single_params=p, single_key="q", mode="single_only", holding_attack=True,
        )
        self.assertEqual(ch_enter.kind, "none")
        self.assertEqual(ch_hold.kind, "single")

    def test_near_gap_excludes_point_blank_mob(self) -> None:
        p = AttackParams(front=220, back=0, up=100, down=40, two_way=False, mode="center", near_gap_px=70.0)
        box = build_box((500.0, 400.0), "right", p, 1366)
        # ax1 应被推到 570，贴脸怪 (530) 不在射程内，远距怪 (650) 命中
        self.assertAlmostEqual(box[0], 570.0, places=2)
        self.assertFalse(in_box((510.0, 360.0, 40.0, 40.0), box, "center"))
        self.assertTrue(in_box((630.0, 360.0, 40.0, 40.0), box, "center"))

    def test_find_best_aoe_stand_x_caps_max_targets_and_avoids_ropes(self) -> None:
        aoe = AttackParams(front=120, back=120, up=100, down=100, two_way=True, max_targets=3)
        # 角色在 200：近处有 3 只怪（220, 240, 260），远处 650 附近有 5 只怪
        # max_targets=3 时两者有效收益都是 3 只，应优先留在近处而非白跑 450px
        mobs = [
            _mob(220, 380), _mob(240, 380), _mob(260, 380),
            _mob(630, 380), _mob(640, 380), _mob(650, 380), _mob(660, 380), _mob(670, 380),
        ]
        res = find_best_aoe_stand_x(
            mobs, aoe, anchor_x=200.0, anchor_y=400.0, x_min=50.0, x_max=900.0, min_targets=2,
        )
        self.assertIsNotNone(res)
        sx, _face, cnt = res
        self.assertEqual(cnt, 3)
        self.assertLess(sx, 350.0)

        # 绳索避让测试：绳索在 [190, 250]，站位必须避开该区间
        mobs_rope = [_mob(220, 380), _mob(230, 380)]
        res_rope = find_best_aoe_stand_x(
            mobs_rope, aoe, anchor_x=220.0, anchor_y=400.0,
            x_min=50.0, x_max=500.0, min_targets=2,
            avoid_x_ranges=[(190.0, 250.0)],
        )
        self.assertIsNotNone(res_rope)
        sx_r, _, _ = res_rope
        self.assertTrue(sx_r <= 190.0 or sx_r >= 250.0, f"站位落入绳索避让带: {sx_r}")

    def test_incoming_mob_wait_and_velocity_tracker(self) -> None:
        tr = MobVelocityTracker(min_track_age_s=0.15)
        tr.update([(700.0, 380.0)], 1.00)
        tr.update([(685.0, 380.0)], 1.10)
        tr.update([(670.0, 380.0)], 1.20)
        vx = tr.velocity_near(670.0, 380.0, 1.20)
        self.assertLess(vx, -50.0)

        # 怪在右侧 +200px，攻击盒 150px（差 50px），怪以 -100px/s 迎面走来 → 0.5s 自己进盒，应原地等
        dec_wait = evaluate_chase_step(dx=200.0, mob_vx=-100.0, attack_reach_px=150.0, incoming_wait_s=0.9)
        self.assertEqual(dec_wait.action, "wait")

        # 怪以 +100px/s 往右逃离 → 外推目标距离应大于 200px
        dec_chase = evaluate_chase_step(dx=200.0, mob_vx=100.0, attack_reach_px=150.0, incoming_wait_s=0.9)
        self.assertEqual(dec_chase.action, "chase")
        self.assertGreater(dec_chase.goal_dx, 200.0)


if __name__ == "__main__":
    unittest.main()
