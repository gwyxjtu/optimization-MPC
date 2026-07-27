'''
测试脚本: 验证基于 KKT/对偶变量 的 eMPC 显式控制器与 Gurobi 在线 MPC 基准的一致性。
'''
import json
import time
import numpy as np
from Model.control_empc import ExplicitController, EMPCFallbackPlanner


def run_test():
    print("=" * 70)
    print("  eMPC (基于 mp-QP / KKT 对偶条件) vs Gurobi 在线 MPC 对比测试")
    print("=" * 70)

    with open("Config/config.json", "rb") as f:
        config = json.load(f)

    print("\n[1] 初始化 eMPC 显式控制器 (离线 mp-QP 求解)...")
    t0 = time.perf_counter()
    empc = ExplicitController(config)
    offline_time = time.perf_counter() - t0
    print(f"    离线求解耗时: {offline_time * 1000:.1f} ms")
    print(f"    生成临界区域数: {len(empc.regions)}")

    print("\n[2] 初始化 Gurobi 在线 MPC 基准...")
    mpc_online = EMPCFallbackPlanner(config)

    # ===================== 多场景测试 =====================
    test_cases = [
        {
            "name": "场景1: 热水罐温度偏低 5℃ (热量缺口)",
            "x_meas": [50.0, 7.0, 50.0],
            "x_ref":  [55.0, 7.0, 50.0],
            "u_ref":  [0.0, 50.0, 0.0, 50.0, 100.0],
            "d_meas": [200.0, 150.0, 100.0, 0.8],
            "d_ref":  [190.0, 150.0, 100.0, 0.8],
        },
        {
            "name": "场景2: 冷水罐温度偏高 3℃ (冷量缺口)",
            "x_meas": [55.0, 12.0, 60.0],
            "x_ref":  [55.0, 9.0, 60.0],
            "u_ref":  [100.0, 200.0, 10.0, 100.0, 150.0],
            "d_meas": [250.0, 200.0, 180.0, 0.5],
            "d_ref":  [250.0, 200.0, 180.0, 0.5],
        },
        {
            "name": "场景3: 储氢量偏低 (需增加电解制氢)",
            "x_meas": [55.0, 7.0, 30.0],
            "x_ref":  [55.0, 7.0, 60.0],
            "u_ref":  [50.0, 100.0, 20.0, 200.0, 200.0],
            "d_meas": [200.0, 100.0, 80.0, 0.6],
            "d_ref":  [200.0, 100.0, 80.0, 0.6],
        },
        {
            "name": "场景4: 无偏差 (参考轨迹精确跟踪)",
            "x_meas": [55.0, 7.0, 50.0],
            "x_ref":  [55.0, 7.0, 50.0],
            "u_ref":  [100.0, 150.0, 10.0, 100.0, 200.0],
            "d_meas": [200.0, 150.0, 100.0, 0.5],
            "d_ref":  [200.0, 150.0, 100.0, 0.5],
        },
        {
            "name": "场景5: 多重偏差 (热偏低 + 冷偏高 + 储氢偏低 + 负荷波动)",
            "x_meas": [48.0, 13.0, 25.0],
            "x_ref":  [55.0, 8.0, 50.0],
            "u_ref":  [50.0, 100.0, 15.0, 150.0, 250.0],
            "d_meas": [230.0, 180.0, 150.0, 0.3],
            "d_ref":  [200.0, 150.0, 120.0, 0.5],
        },
    ]

    labels = ["p_fc", "p_hp", "p_el", "p_eb", "p_pur"]

    for tc in test_cases:
        print(f"\n{'='*60}")
        print(f"  {tc['name']}")
        print(f"{'='*60}")
        print(f"  x_meas = {tc['x_meas']}")
        print(f"  x_ref  = {tc['x_ref']}")
        print(f"  u_ref  = {tc['u_ref']}")

        # Gurobi 在线 MPC
        t1 = time.perf_counter()
        u_mpc = mpc_online.solve(
            tc['x_meas'], tc['x_ref'], tc['u_ref'], tc['d_meas'], tc['d_ref'])
        mpc_us = (time.perf_counter() - t1) * 1e6

        # eMPC 显式查表
        t2 = time.perf_counter()
        u_empc = empc.solve(
            tc['x_meas'], tc['x_ref'], tc['u_ref'], tc['d_meas'], tc['d_ref'])
        empc_us = (time.perf_counter() - t2) * 1e6

        print(f"\n  {'变量':<8} {'Gurobi MPC':>12} {'eMPC 查表':>12} {'偏差':>10}")
        print(f"  {'-'*44}")
        max_err = 0
        for i, lb in enumerate(labels):
            err = abs(u_empc[i] - u_mpc[i])
            max_err = max(max_err, err)
            print(f"  {lb:<8} {u_mpc[i]:>12.4f} {u_empc[i]:>12.4f} {err:>10.4f}")

        print(f"\n  Gurobi 耗时: {mpc_us/1000:.3f} ms  |  eMPC 耗时: {empc_us:.1f} μs", end="")
        if empc_us > 0:
            print(f"  |  加速比: {mpc_us/empc_us:.0f}x")
        else:
            print()
        if max_err < 1.0:
            print(f"  ✅ 最大偏差 {max_err:.4f} — 与 Gurobi 基准高度一致!")
        else:
            print(f"  ⚠️  最大偏差 {max_err:.4f} — 存在差异 (可能由数值精度或区域边界引起)")

    # ===================== 批量速度测试 =====================
    print(f"\n{'='*60}")
    print("  批量速度测试 (1000 次随机调用)")
    print(f"{'='*60}")
    np.random.seed(42)
    n_runs = 1000
    empc_times = []
    mpc_times = []

    for _ in range(n_runs):
        x_m = [np.random.uniform(40, 70), np.random.uniform(5, 12), np.random.uniform(20, 80)]
        x_r = [np.random.uniform(50, 60), np.random.uniform(6, 10), np.random.uniform(40, 70)]
        u_r = [np.random.uniform(0, 300), np.random.uniform(0, 300),
               np.random.uniform(0, 30), np.random.uniform(0, 600), 200.0]
        d_m = [np.random.uniform(100, 300), np.random.uniform(50, 250),
               np.random.uniform(50, 200), np.random.uniform(0, 1)]
        d_r = d_m

        t1 = time.perf_counter()
        empc.solve(x_m, x_r, u_r, d_m, d_r)
        empc_times.append((time.perf_counter() - t1) * 1e6)

    # 仅对前 100 次做 Gurobi 对比 (Gurobi 较慢)
    for i in range(min(100, n_runs)):
        np.random.seed(42 + i)
        x_m = [np.random.uniform(40, 70), np.random.uniform(5, 12), np.random.uniform(20, 80)]
        x_r = [np.random.uniform(50, 60), np.random.uniform(6, 10), np.random.uniform(40, 70)]
        u_r = [np.random.uniform(0, 300), np.random.uniform(0, 300),
               np.random.uniform(0, 30), np.random.uniform(0, 600), 200.0]
        d_m = [np.random.uniform(100, 300), np.random.uniform(50, 250),
               np.random.uniform(50, 200), np.random.uniform(0, 1)]
        d_r = d_m

        t1 = time.perf_counter()
        mpc_online.solve(x_m, x_r, u_r, d_m, d_r)
        mpc_times.append((time.perf_counter() - t1) * 1e6)

    print(f"\n  eMPC 查表: 平均 {np.mean(empc_times):.1f} μs | "
          f"中位数 {np.median(empc_times):.1f} μs | "
          f"最大 {np.max(empc_times):.1f} μs")
    print(f"  Gurobi MPC: 平均 {np.mean(mpc_times):.1f} μs | "
          f"中位数 {np.median(mpc_times):.1f} μs | "
          f"最大 {np.max(mpc_times):.1f} μs")
    if np.mean(empc_times) > 0:
        print(f"  平均加速比: {np.mean(mpc_times)/np.mean(empc_times):.0f}x")


if __name__ == "__main__":
    run_test()
