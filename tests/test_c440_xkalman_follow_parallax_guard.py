"""C-440：XKalman / UnifiedNavEstimator follow 视差冻结散度重置回归测试。

复现 C-439 B1 实机根因：
  在 101000000 怀旧服 follow 模式下，远景视差导致 estimate_bg_cam_dx() 持续低报
  cam_dx_screen≈0，45Hz step_micro() 压塌 p00 并把 kf.x 钉死在起跳侧 ±85~100px。
验证修复后：
  1. Path B 在 micro_alive 时遇到宏观真值偏离 > max(24, 1.5*qs) 立即强制吸附复位；
  2. follow 视差触发散度复位后，自动进入 2s follow 抑制窗口，退回纯小地图 + 路径 A，
     误差收敛在 16px 量级内，不再钉死在 ±85~100px；
  3. 死区（left_deadzone / right_deadzone）不受 follow 抑制影响；
  4. cd.valid=True 且宏观真值新鲜时，update_micro() 同样执行散度复位。
"""
import unittest

from src.vision.x_kalman import CameraDeadzoneProjector, UnifiedNavEstimator, XKalman


class TestC440XKalmanFollowParallaxGuard(unittest.TestCase):
    def test_follow_parallax_zero_cam_dx_does_not_freeze_kf_x(self):
        kf = XKalman(walk_speed_px_s=125.0)
        proj = CameraDeadzoneProjector(map_bounds=(-1200.0, 2000.0), frame_w=1366.0)
        nav = UnifiedNavEstimator(kf, proj, quant_step=16.0)

        t = 10.0
        true_wx = 300.0
        nav.update_macro(t, true_wx, -500.0, matched=True, dir_cmd=1)

        # 模拟 1.5s 持续向右行走（125px/s，总位移 ~187.5px）：
        # 45Hz 微观测持续报告 cd.valid=True 但受远景视差影响 cam_dx_screen=0.0（Δwx=0），
        # 20Hz 宏观小地图持续报告真实 16px 量化坐标。
        max_err_after_warmup = 0.0
        for i in range(1, 68):
            t += 1.0 / 45.0
            true_wx += 125.0 / 45.0
            if i % 2 == 0:
                q_wx = round(true_wx / 16.0) * 16.0
                nav.update_macro(t, q_wx, -500.0, matched=True, dir_cmd=1)
            ns = nav.update_micro(
                t, anchor_x=683.0, anchor_score=0.95, cam_dx_screen=0.0, dir_cmd=1
            )
            self.assertIsNotNone(ns)
            if i >= 15:  # 触发首次视差抑制后，全程紧跟宏观真值
                max_err_after_warmup = max(max_err_after_warmup, abs(ns.world_x - true_wx))

        self.assertGreaterEqual(nav.follow_parallax_resets, 1)
        self.assertLessEqual(
            max_err_after_warmup, 28.0,
            f"follow 视差下 kf.x 仍严重漂移：max_err={max_err_after_warmup:.1f}px",
        )
        self.assertLessEqual(abs(float(kf.x) - true_wx), 18.0)

    def test_deadzone_not_blocked_during_follow_suppression(self):
        kf = XKalman(walk_speed_px_s=125.0)
        proj = CameraDeadzoneProjector(map_bounds=(0.0, 3000.0), frame_w=1366.0)
        nav = UnifiedNavEstimator(kf, proj, quant_step=16.0)

        t = 50.0
        nav.update_macro(t, 200.0, 400.0, matched=True, dir_cmd=1)
        # 人为置入 follow 抑制窗口，但角色位于 left_deadzone（x=200 <= 667）
        nav._follow_suppress_until = t + 2.0
        nav.update_micro(t + 0.02, anchor_x=200.0, anchor_score=0.95, cam_dx_screen=0.0, dir_cmd=1)
        ns = nav.update_micro(t + 0.04, anchor_x=203.0, anchor_score=0.95, cam_dx_screen=0.0, dir_cmd=1)
        self.assertIsNotNone(ns)
        self.assertEqual(ns.regime, "left_deadzone")
        self.assertTrue(ns.micro_active)
        self.assertGreater(ns.world_x, 201.0)

    def test_update_micro_resets_when_cd_valid_and_fresh_macro_diverges(self):
        kf = XKalman(walk_speed_px_s=125.0)
        proj = CameraDeadzoneProjector(map_bounds=(-1200.0, 2000.0), frame_w=1366.0)
        nav = UnifiedNavEstimator(kf, proj, quant_step=16.0)

        t = 30.0
        nav.update_macro(t, 400.0, -500.0, matched=True, dir_cmd=0)
        # 预热 projector
        nav.update_micro(t + 0.02, anchor_x=683.0, anchor_score=0.95, cam_dx_screen=0.0, dir_cmd=0)
        # 人为制造 kf.x 偏离新鲜宏观真值 +60px，下一帧即便 cd.valid=True 也必须立即复位
        kf.x = 460.0
        nav.macro_wx = 400.0
        nav.macro_ts = t + 0.03
        ns = nav.update_micro(t + 0.04, anchor_x=683.0, anchor_score=0.95, cam_dx_screen=0.0, dir_cmd=0)
        self.assertIsNotNone(ns)
        self.assertAlmostEqual(ns.world_x, 400.0, places=3)
        self.assertEqual(ns.regime, "minimap_only")
        self.assertFalse(ns.micro_active)
        self.assertGreater(nav._follow_suppress_until, t + 1.5)


if __name__ == "__main__":
    unittest.main()
