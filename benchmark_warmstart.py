"""
eMPC warm-start 性能测试
模拟真实时序控制: 连续 100 步,参数缓慢变化
"""
import json
import time
import numpy as np
from Model.control_empc import ExplicitController

def benchmark():
    with open("Config/config.json", "rb") as f:
        config = json.load(f)

    empc = ExplicitController(config)
    n_regions = len(empc.regions)

    # 打印区域分布
    active_set_sizes = [len(r['active_set']) for r in empc.regions]
    print(f"总区域数: {n_regions}")
    print(f"活跃集大小分布: min={min(active_set_sizes)}, max={max(active_set_sizes)}")
    for k in range(5):
        cnt = sum(1 for s in active_set_sizes if s == k)
        print(f"  |A|={k}: {cnt} 个区域")

    # 空区域 (|A|=0) 的位置
    empty_regions_idx = [i for i, r in enumerate(empc.regions) if len(r['active_set']) == 0]
    print(f"  空区域 (|A|=0) 在索引: {empty_regions_idx}")

    # ========== 时序控制仿真 ==========
    N_STEPS = 200
    np.random.seed(42)

    # 基础场景, 每步在状态上叠加小幅度随机扰动模拟真实运行
    x_meas_base = [55.0, 7.0, 50.0]
    x_ref = [55.0, 7.0, 50.0]
    u_ref = [100.0, 150.0, 10.0, 100.0, 200.0]
    d_meas_base = [200.0, 150.0, 100.0, 0.5]
    d_ref = [200.0, 150.0, 100.0, 0.5]

    # ===== 测试 A: 有 warm-start (连续调用,不清除状态) =====
    empc._last_region_idx = None  # 重置
    times_warm = []
    hits_warm = []
    region_seq_warm = []

    for step in range(N_STEPS):
        noise_x = np.random.normal(0, 0.5, 3)
        noise_d = np.random.normal(0, 2.0, 4)
        x_meas = [x_meas_base[i] + noise_x[i] for i in range(3)]
        d_meas = [d_meas_base[i] + noise_d[i] for i in range(4)]

        prev_region = empc._last_region_idx
        t0 = time.perf_counter()
        u = empc.solve(x_meas, x_ref, u_ref, d_meas, d_ref)
        elapsed = (time.perf_counter() - t0) * 1e6
        times_warm.append(elapsed)
        hits_warm.append(1 if prev_region is not None and prev_region == empc._last_region_idx else 0)
        region_seq_warm.append(empc._last_region_idx)

    # ===== 测试 B: 无 warm-start (每步新建 controller, 强制全表扫描) =====
    empc_base = ExplicitController(config)
    times_cold = []
    hits_cold = []
    region_seq_cold = []

    for step in range(N_STEPS):
        # 清除 warm-start 状态
        empc_base._last_region_idx = None
        noise_x = np.random.normal(0, 0.5, 3)
        noise_d = np.random.normal(0, 2.0, 4)
        x_meas = [x_meas_base[i] + noise_x[i] for i in range(3)]
        d_meas = [d_meas_base[i] + noise_d[i] for i in range(4)]

        t0 = time.perf_counter()
        u = empc_base.solve(x_meas, x_ref, u_ref, d_meas, d_ref)
        elapsed = (time.perf_counter() - t0) * 1e6
        times_cold.append(elapsed)
        hits_cold.append(0)  # 永远是从 None 开始
        region_seq_cold.append(empc_base._last_region_idx)

    # ===== 结果 =====
    print(f"\n{'='*60}")
    print(f"时序控制仿真 ({N_STEPS} 步连续调用, 每步加小扰动)")
    print(f"{'='*60}")

    print(f"\n--- 测试 A: 有 warm-start ---")
    print(f"  平均耗时:     {np.mean(times_warm):.1f} μs")
    print(f"  中位数耗时:   {np.median(times_warm):.1f} μs")
    print(f"  最小耗时:     {np.min(times_warm):.1f} μs")
    print(f"  最大耗时:     {np.max(times_warm):.1f} μs")
    print(f"  warm-start 命中: {sum(hits_warm)}/{N_STEPS} (命中率 {100*sum(hits_warm)/N_STEPS:.0f}%)")
    # 分析区域分布
    unique_regions = set(region_seq_warm)
    print(f"  命中的不同区域数: {len(unique_regions)}")
    region_counts = {}
    for r in region_seq_warm:
        region_counts[r] = region_counts.get(r, 0) + 1
    print(f"  区域分布 top-5: {sorted(region_counts.items(), key=lambda x: -x[1])[:5]}")

    # 拆分命中 vs 未命中的耗时
    hit_times = [times_warm[i] for i in range(N_STEPS) if hits_warm[i] == 1]
    miss_times = [times_warm[i] for i in range(N_STEPS) if hits_warm[i] == 0]
    if hit_times:
        print(f"\n  warm-start 命中时: avg {np.mean(hit_times):.1f} μs, median {np.median(hit_times):.1f} μs")
    if miss_times:
        print(f"  warm-start 未命中: avg {np.mean(miss_times):.1f} μs, median {np.median(miss_times):.1f} μs")

    print(f"\n--- 测试 B: 无 warm-start (强制全表扫描) ---")
    print(f"  平均耗时:     {np.mean(times_cold):.1f} μs")
    print(f"  中位数耗时:   {np.median(times_cold):.1f} μs")
    print(f"  最小耗时:     {np.min(times_cold):.1f} μs")
    print(f"  最大耗时:     {np.max(times_cold):.1f} μs")

    # ===== 精确对比: 同输入下 warm-start vs cold =====
    print(f"\n{'='*60}")
    print(f"精确对比: 同一状态向量, 有/无 warm-start")
    print(f"{'='*60}")

    # 建一个不在索引 0 的测试 θ, 让全表扫描需要多查几轮
    # 直接用场景 5 的多重偏差场景 (这个场景不会命中无约束区域)
    x_test = [48.0, 13.0, 25.0]
    x_ref_t = [55.0, 8.0, 50.0]
    u_ref_t = [50.0, 100.0, 15.0, 150.0, 250.0]
    d_test = [230.0, 180.0, 150.0, 0.3]
    d_ref_t = [200.0, 150.0, 120.0, 0.5]

    # Cold: 重置 warm-start
    empc2 = ExplicitController(config)
    empc2._last_region_idx = None
    t0 = time.perf_counter()
    for _ in range(100):
        empc2._last_region_idx = None
        empc2.solve(x_test, x_ref_t, u_ref_t, d_test, d_ref_t)
    t_cold = (time.perf_counter() - t0) / 100 * 1e6
    cold_start_region = empc2._last_region_idx

    # Warm: 预填充上次区域索引
    empc2._last_region_idx = cold_start_region
    t0 = time.perf_counter()
    u_results = []
    for _ in range(1000):
        u_results.append(empc2.solve(x_test, x_ref_t, u_ref_t, d_test, d_ref_t))
    t_warm = (time.perf_counter() - t0) / 1000 * 1e6
    warm_region = empc2._last_region_idx

    print(f"  匹配区域索引: {cold_start_region}")
    print(f"  Cold (无 warm-start): {t_cold:.1f} μs")
    print(f"  Warm (有 warm-start): {t_warm:.1f} μs")
    print(f"  加速比: {t_cold/t_warm:.1f}x")

    # 验证 warm-start 和 cold 结果一致
    empc2._last_region_idx = None
    u_cold = empc2.solve(x_test, x_ref_t, u_ref_t, d_test, d_ref_t)
    empc2._last_region_idx = cold_start_region
    u_warm = empc2.solve(x_test, x_ref_t, u_ref_t, d_test, d_ref_t)
    if np.allclose(u_cold, u_warm, atol=1e-6):
        print(f"\n  ✅ warm-start 与 cold 结果一致")
    else:
        print(f"\n  ❌ 结果不一致! cold={u_cold}, warm={u_warm}")

    print(f"\n{'='*60}")
    print(f"结论")
    print(f"{'='*60}")

    # 分析区域切换频率
    if len(unique_regions) <= 3:
        print(f"  区域切换极少 ({len(unique_regions)} 个不同区域 / {N_STEPS} 步)")
        print(f"  → warm-start 在时序控制中命中率极高")
    else:
        print(f"  区域切换频繁 ({len(unique_regions)} 个不同区域 / {N_STEPS} 步)")

    if hit_times:
        print(f"  warm-start 命中时速度: {np.mean(hit_times):.0f} μs")
        print(f"  warm-start 未命中时速度: {np.mean(miss_times):.0f} μs (相当于全表扫描)")
        print(f"  时序控制中 warm-start 命中率: {100*sum(hits_warm)/N_STEPS:.0f}%")

if __name__ == "__main__":
    benchmark()
