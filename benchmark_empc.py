"""
eMPC 在线查表性能诊断 —— 精确拆解每步耗时 (Np=12 预测时域, Nc=1 move blocking)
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

    # 统计区域规模
    region_sizes = []
    for r in empc.regions:
        A = r['A_region']
        n_ineq = A.shape[0] if len(A.shape) == 2 else 0
        region_sizes.append((len(r['active_set']), n_ineq))
    
    print(f"总区域数: {n_regions}")
    print(f"活跃集大小分布: min={min(s[0] for s in region_sizes)}, max={max(s[0] for s in region_sizes)}")
    print(f"区域不等式数分布: min={min(s[1] for s in region_sizes)}, max={max(s[1] for s in region_sizes)}")
    print(f"空区域(0条不等式)数: {sum(1 for s in region_sizes if s[1]==0)}")
    
    # 构造一个测试 θ
    psi = np.array([50.0, 7.0, 50.0])
    u_ref = np.array([0.0, 50.0, 0.0, 50.0, 100.0])
    x_ref = np.array([55.0, 7.0, 50.0])
    theta = np.concatenate([psi, u_ref[:4], x_ref, [0.0]])

    # ========== 耗时拆解 ==========
    print(f"\n{'='*60}")
    print(f"在线求解耗时拆解 (遍历 {n_regions} 个区域)")
    print(f"{'='*60}")

    N_WARMUP = 100
    N_TEST = 1000

    # A@theta 检查耗时
    t0 = time.perf_counter()
    for _ in range(N_WARMUP):
        for region in empc.regions:
            A = region['A_region']
            b = region['b_region']
            if len(b) == 0:
                pass
            else:
                _ok = np.all(A @ theta <= b + 1e-6)
    t_warmup = time.perf_counter()

    t_check = time.perf_counter()
    match_count = 0
    for region in empc.regions:
        A = region['A_region']
        b = region['b_region']
        if len(b) == 0 or np.all(A @ theta <= b + 1e-6):
            match_count += 1
    t_check_total = time.perf_counter() - t_check
    print(f"\n  ① A@theta ≤ b 点定位: {t_check_total*1e6:.0f} μs/次")
    print(f"   匹配区域数: {match_count}/{n_regions}")

    # F@theta 计算耗时
    t_control = time.perf_counter()
    for region in empc.regions:
        A = region['A_region']
        b = region['b_region']
        if len(b) == 0 or np.all(A @ theta <= b + 1e-6):
            u_opt = region['F_u'] @ theta + region['g_u']
    t_control_total = time.perf_counter() - t_control
    print(f"\n② F@θ + g 控制律计算: {t_control_total*1e6:.0f} μs/次 (仅匹配区域)")

    # 完整 solve 耗时 (含目标值计算)
    t_full = time.perf_counter()
    for _ in range(N_TEST):
        empc.solve(
            [50.0, 7.0, 50.0],
            [55.0, 7.0, 50.0],
            [0.0, 50.0, 0.0, 50.0, 100.0],
            [200.0, 150.0, 100.0, 0.8],
            [190.0, 150.0, 100.0, 0.8]
        )
    t_full_total = (time.perf_counter() - t_full) / N_TEST
    print(f"\n③ 完整 solve (含目标值+clip+购电): {t_full_total*1e6:.0f} μs/次")

    # 向量化尝试: 把所有区域的 A 和 b 堆成一个大矩阵一次性判断
    print(f"\n{'='*60}")
    print(f"优化方案评估")
    print(f"{'='*60}")

    # 找出最大行数, pad 到相同尺寸
    max_rows = max(r['A_region'].shape[0] for r in empc.regions)
    n_theta = empc.n_theta

    # 构造堆叠矩阵 (形状大,存不下就跳过)
    try:
        A_batch = np.zeros((n_regions, max_rows, n_theta))
        b_batch = np.zeros((n_regions, max_rows))
        mask = np.zeros((n_regions, max_rows), dtype=bool)

        for i, r in enumerate(empc.regions):
            nr = r['A_region'].shape[0]
            if nr == 0:
                mask[i, :] = True  # 空区域总是匹配
            else:
                A_batch[i, :nr, :] = r['A_region']
                b_batch[i, :nr] = r['b_region']
                mask[i, :nr] = True  # 有效行

        # 向量化点定位
        t_vec = time.perf_counter()
        for _ in range(N_TEST):
            prod = A_batch @ theta  # (n_regions, max_rows,)
            valid = np.all(np.where(mask, prod <= b_batch + 1e-6, True), axis=1)
        t_vec_total = (time.perf_counter() - t_vec) / N_TEST
        print(f"向量化 A@θ ≤ b: {t_vec_total*1e6:.0f} μs/次")
        print(f"加速比: {t_full_total / t_vec_total:.1f}x")
    except MemoryError as e:
        print(f"向量化方案因内存不足无法测试: {e}")
        print(f"需要 {n_regions * max_rows * n_theta * 8 / 1024**2:.0f} MB + pad")

    # 方案: 只检查前几个最小活跃集的区域 (大概率匹配)
    print(f"\n--- 截断搜索策略 ---")
    for truncate in [5, 10, 20, 50, 100, 200]:
        t_trunc = time.perf_counter()
        found = False
        for _ in range(N_TEST):
            for region in empc.regions[:truncate]:
                A = region['A_region']
                b = region['b_region']
                if len(b) == 0 or np.all(A @ theta <= b + 1e-6):
                    _u = region['F_u'] @ theta + region['g_u']
                    found = True
                    break
        t_trunc_total = (time.perf_counter() - t_trunc) / N_TEST
        # 验证截断搜索是否找得到解
        # 先找出实际匹配区域
        actual_match = -1
        for i, region in enumerate(empc.regions):
            A = region['A_region']
            b = region['b_region']
            if len(b) == 0 or np.all(A @ theta <= b + 1e-6):
                actual_match = i
                break
        print(f"  前{truncate:>4}个区域: {t_trunc_total*1e6:>8.0f} μs  |  "
              f"首个匹配在第{actual_match}区 (索引0起)" +
              (f" ✅ 可命中" if actual_match < truncate else " ❌ 会错过"))

    # 结论
    print(f"\n{'='*60}")
    print(f"诊断结论")
    print(f"{'='*60}")
    print(f"瓶颈: 958 个区域逐个 Python for-loop + np.all(A@θ≤b)")
    print(f"  ① 点定位: ~{t_check_total*1e6:.0f} μs (占{100*t_check_total/t_full_total:.0f}%)")
    print(f"  ② 控制律: ~{t_control_total*1e6:.0f} μs")
    print(f"  ③ 完整调用: ~{t_full_total*1e6:.0f} μs")
    print(f"Gurobi: ~300 μs → eMPC慢了 {t_full_total*1e6/300:.1f}x")
    print(f"\n优化方向:")
    print(f"  1. 向量化 (A_batch @ theta) 一次性判断所有区域")
    print(f"  2. KD-Tree / BSP 空间分区 → O(log n_regions)")
    print(f"  3. 提前终止 (区域按活跃集排序,首匹配即返回)")
    print(f"  4. 预计算距离/缓存 (相近θ可不重新搜索)")

if __name__ == "__main__":
    benchmark()
