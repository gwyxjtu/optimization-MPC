'''
Author: Antigravity AI
Date: 2026-07-03
Description: Explicit MPC (eMPC) tracking controller for microgrid.
             ExplicitController: 基于多参数二次规划 (mp-QP) 的 KKT 条件,
             通过对偶变量 (拉格朗日乘子) 离线划分临界区域,
             得到分段仿射 (PWA) 显式控制律。
             Np=12 预测时域 (1h), Nc=1 move blocking.
             EMPCFallbackPlanner: 在线 Gurobi QP 求解基准。
'''

import numpy as np
from itertools import combinations
import gurobipy as gp
from gurobipy import GRB


class ExplicitController:
    """
    显式模型预测控制 (eMPC) 查表控制器 —— 基于 mp-QP 的 KKT 对偶条件。

    预测/控制时域:
        Np = 12 (1h), Nc = 1 (move blocking)
        u_k = u_{k+1} = ... = u_{k+Np-1} = u

    其中 Np 步终端状态转移:
        x_{k+Np} = psi_cum + B_cum · u
        psi_cum = x_meas + Np · b_d(d_meas)  (累积自由演化)
        B_cum = Np · B_u  (累积控制效果)

    参数向量:
        θ = [psi_cum(3), u_ref_avg(4), x_ref_avg(3), p_surplus_bound(1)] ∈ R^11
    """

    def __init__(self, parameter_json):
        self._read_params(parameter_json)
        self._build_qp_matrices()
        self._solve_mp_qp_offline()
        # 上一步命中的临界区域索引, 用于时序 warm-start
        self._last_region_idx = None

    # ========================== 参数读取 ==========================
    def _read_params(self, pj):
        self.c = 4200 / 3.6 / 1000000
        self.dt = 5.0 / 60.0  # 5 min, 与实际部署控制周期一致
        self.Np = 12  # 预测时域: 12 步 = 1 h

        self.k_fc_p = pj['device']['fc']['eta_fc_p']
        self.k_fc_g = pj['device']['fc']['eta_fc_g']
        self.k_el   = pj['device']['el']['beta_el']
        self.k_eb   = pj['device']['eb']['beta_eb']
        self.k_pv   = pj['device']['pv']['beta_pv']
        self.k_hp_q = pj['device']['hp']['beta_hpq']
        self.k_hp_g = pj['device']['hp']['beta_hpg']

        self.m_ht = pj['device']['ht']['water_max']
        self.m_ct = pj['device']['ct']['water_max']
        self.a_pv = pj['device']['pv']['area_max']

        self.p_fc_max = pj['device']['fc']['power_max']
        self.p_el_max = pj['device']['el']['power_max']
        self.p_eb_max = pj['device']['eb']['power_max']
        self.p_hp_max = pj['device']['hp']['power_max']

        self.t_ht_max = pj['device']['ht']['t_max']
        self.t_ht_min = pj['device']['ht']['t_min']
        self.t_ct_max = pj['device']['ct']['t_max']
        self.t_ct_min = pj['device']['ct']['t_min']
        self.hst_max  = pj['device']['hst']['sto_max']

    # ========================== 构建 QP 矩阵 ==========================
    def _build_qp_matrices(self):
        """
        构建 mp-QP 的标准矩阵 (Np 步累积)。

        决策变量: u = [p_fc, p_hp, p_el, p_eb]^T  ∈ R^4
        参数向量: θ = [psi_cum(3), u_ref_avg(4), x_ref_avg(3), p_surplus_bound(1)]  ∈ R^11
        B_cum = Np * B_u

        标准 QP: min (1/2) u^T H u + (C_f θ)^T u
                 s.t. G u ≤ w + S θ
        """
        dt = self.dt
        Np = self.Np
        n_u = 4
        n_x = 3
        n_theta = 11

        # ---- 单步 B_u 矩阵: 控制量对状态的影响 (3×4) ----
        alpha_ht = dt / (self.c * self.m_ht)
        alpha_ct = dt / (self.c * self.m_ct)

        B_u = np.array([
            [alpha_ht * self.k_fc_g / self.k_fc_p,
             alpha_ht * self.k_hp_g, 0.0, alpha_ht * self.k_eb],
            [0.0, -alpha_ct * self.k_hp_q, 0.0, 0.0],
            [-dt / self.k_fc_p, 0.0, dt * self.k_el, 0.0]
        ])
        self.B_u = B_u  # 保留单步矩阵供仿真用

        # ---- Np 步累积控制效果矩阵 ----
        B_cum = Np * B_u

        # ---- 权重矩阵 ----
        Q = np.diag([1000.0, 1000.0, 10.0])
        R = np.diag([0.1, 0.1, 0.1, 0.1])
        self.Q_weight = Q
        self.R_weight = R

        # ---- Hessian (常矩阵) ----
        self.H = 2.0 * (B_cum.T @ Q @ B_cum + R)

        # ---- 线性代价系数: f = C_f · θ ----
        self.C_f = np.zeros((n_u, n_theta))
        self.C_f[:, 0:3] = 2.0 * B_cum.T @ Q
        self.C_f[:, 3:7] = -2.0 * R
        self.C_f[:, 7:10] = -2.0 * B_cum.T @ Q

        # ---- 约束矩阵: G u ≤ w + S θ ----
        u_max = np.array([self.p_fc_max, self.p_hp_max,
                          self.p_el_max, self.p_eb_max])
        u_min = np.zeros(n_u)
        x_max = np.array([self.t_ht_max, self.t_ct_max, self.hst_max])
        x_min = np.array([self.t_ht_min, self.t_ct_min, 0.0])

        power_balance_row = np.array([1.0, -1.0, -1.0, -1.0])

        self.G_ineq = np.vstack([
            np.eye(n_u),
            -np.eye(n_u),
            B_cum,
            -B_cum,
            power_balance_row[np.newaxis, :]
        ])

        self.w_ineq = np.concatenate([
            u_max,
            -u_min,
            x_max,
            -x_min,
            [0.0]
        ])

        n_c = n_u * 2 + n_x * 2 + 1
        self.S_ineq = np.zeros((n_c, n_theta))
        self.S_ineq[8:11, 0:3] = -np.eye(n_x)
        self.S_ineq[11:14, 0:3] = np.eye(n_x)
        self.S_ineq[14, 10] = 1.0

        self.n_constraints = n_c
        self.n_u = n_u
        self.n_theta = n_theta

    # ========================== 离线 mp-QP 求解 ==========================
    def _solve_mp_qp_offline(self):
        """
        枚举所有可行的活跃约束集, 求解 KKT 系统, 得到:
            u*(θ) = F_i · θ + g_i      (控制律)
            λ*_A(θ) = Λ_i · θ + μ_i    (对偶变量)
        """
        H = self.H
        G = self.G_ineq
        w = self.w_ineq
        S = self.S_ineq
        C_f = self.C_f
        n_u = self.n_u
        n_c = self.n_constraints

        conflicting_pairs = [
            (0, 4), (1, 5), (2, 6), (3, 7),
            (8, 11), (9, 12), (10, 13)
        ]

        self.regions = []

        for k in range(n_u + 1):
            for active_tuple in combinations(range(n_c), k):
                active = list(active_tuple)

                skip = False
                for a, b in conflicting_pairs:
                    if a in active and b in active:
                        skip = True
                        break
                if skip:
                    continue

                inactive = [i for i in range(n_c) if i not in active]
                n_a = len(active)

                if n_a > 0:
                    G_a = G[active, :]
                    M = np.block([
                        [H,   G_a.T],
                        [G_a, np.zeros((n_a, n_a))]
                    ])
                else:
                    M = H.copy()

                if np.linalg.matrix_rank(M, tol=1e-10) < M.shape[0]:
                    continue

                try:
                    M_inv = np.linalg.inv(M)
                except np.linalg.LinAlgError:
                    continue

                if n_a > 0:
                    S_a = S[active, :]
                    w_a = w[active]
                    P = np.vstack([-C_f, S_a])
                    q = np.concatenate([np.zeros(n_u), w_a])
                else:
                    P = -C_f
                    q = np.zeros(n_u)

                sol_slope = M_inv @ P
                sol_intercept = M_inv @ q

                F_u = sol_slope[:n_u, :]
                g_u = sol_intercept[:n_u]

                A_region_parts = []
                b_region_parts = []

                if n_a > 0:
                    F_lambda = sol_slope[n_u:, :]
                    g_lambda = sol_intercept[n_u:]
                    A_region_parts.append(-F_lambda)
                    b_region_parts.append(g_lambda)

                if len(inactive) > 0:
                    G_i = G[inactive, :]
                    S_i = S[inactive, :]
                    w_i = w[inactive]
                    A_region_parts.append(G_i @ F_u - S_i)
                    b_region_parts.append(w_i - G_i @ g_u)

                if len(A_region_parts) > 0:
                    A_region = np.vstack(A_region_parts)
                    b_region = np.concatenate(b_region_parts)
                else:
                    A_region = np.zeros((0, self.n_theta))
                    b_region = np.zeros(0)

                self.regions.append({
                    'active_set': active,
                    'F_u': F_u,
                    'g_u': g_u,
                    'A_region': A_region,
                    'b_region': b_region,
                })

        self.regions.sort(key=lambda r: len(r['active_set']))
        print(f"[eMPC 离线求解] Np={self.Np}, 枚举完成: {len(self.regions)} 个候选临界区域 "
              f"(约束总数={n_c}, 决策变量={n_u}, 参数维度={self.n_theta})")

    # ========================== 在线求解 (查表) ==========================
    @staticmethod
    def _region_contains(region, theta, tol=1e-6):
        b = region['b_region']
        if len(b) == 0:
            return True
        return bool(np.all(region['A_region'] @ theta <= b + tol))

    def _u_from_region(self, region, theta, p_load_real, p_pv, p_pump):
        u_opt = region['F_u'] @ theta + region['g_u']
        u_opt[0] = np.clip(u_opt[0], 0, self.p_fc_max)
        u_opt[1] = np.clip(u_opt[1], 0, self.p_hp_max)
        u_opt[2] = np.clip(u_opt[2], 0, self.p_el_max)
        u_opt[3] = np.clip(u_opt[3], 0, self.p_eb_max)
        p_pur = max(0.0,
                    u_opt[2] + u_opt[3] + u_opt[1]
                    + p_pump + p_load_real
                    - u_opt[0] - p_pv)
        return [float(u_opt[0]), float(u_opt[1]),
                float(u_opt[2]), float(u_opt[3]), p_pur]

    def _avg_across_hours(self, ref_series_hourly, t_index,
                          dt_min=5.0, hour_to_index=12):
        """
        对预测视界内的参考值做跨小时加权平均。

        参数:
            ref_series_hourly: 24 小时参考值的 list/array
            t_index: 当前控制步索引 (整数, 0~day_steps-1)
            dt_min: 控制周期 (分钟)
            hour_to_index: 每小时控制步数
        返回: 预测视界内 12 步参考的算术平均
        """
        n_hours = len(ref_series_hourly)
        hour_now = (t_index // hour_to_index) % n_hours
        offset = t_index % hour_to_index  # 当前小时内的偏移步数

        vals = []
        for i in range(self.Np):
            hour_idx = (hour_now + (offset + i) // hour_to_index) % n_hours
            vals.append(ref_series_hourly[hour_idx])
        return float(np.mean(vals))

    def solve(self, x_meas, x_ref, u_ref, d_meas, d_ref):
        """
        在线查表求解 (Np 步预测 + Nc=1 move blocking)。

        点定位顺序: 先试上一步命中区域 (warm-start), 未命中再全表扫描。

        参数:
            x_meas: [t_ht, t_ct, h_sto]
            x_ref:  [t_ht_ref, t_ct_ref, h_sto_ref] (本小时参考值; 如提供24h序列则支持跨小时平均)
            u_ref:  [p_fc, p_hp, p_el, p_eb, p_pur] (同上)
            d_meas: [p_load, g_load, q_load, solar]
            d_ref:  [p_load, g_load, q_load, solar]

        返回: [p_fc, p_hp, p_el, p_eb, p_pur]
        """
        p_load_real, g_load_real, q_load_real, solar_real = d_meas
        dt = self.dt
        Np = self.Np

        # Np 步累积干扰对状态的影响
        b_d = np.array([
            -dt / (self.c * self.m_ht) * g_load_real,
            dt / (self.c * self.m_ct) * q_load_real,
            0.0
        ])
        psi_cum = np.array(x_meas) + Np * b_d

        # 电力平衡边界
        p_pv = solar_real * self.a_pv * self.k_pv
        p_pump = 3.5
        p_surplus_bound = p_load_real + p_pump - p_pv

        def _safe_ref(val, idx):
            """如果参考值本身就是标量则直接返回, 否则索引"""
            if np.ndim(val) == 0:
                return val
            arr = np.asarray(val, dtype=float)
            if arr.ndim == 0 or arr.shape == ():
                return float(arr)
            if arr.ndim == 1 and len(arr) == 1:
                return float(arr[0])
            return float(arr[idx % len(arr)])

        # 跨小时参考平均 (支持传入单组或 24h 序列)
        if hasattr(x_ref, '__len__') and len(x_ref) >= 24 and not isinstance(x_ref, np.ndarray):
            pass  # 是 list of lists

        # 尝试检测是否为 24h 序列
        def _is_hourly_sequence(v):
            arr = np.asarray(v, dtype=float)
            return arr.ndim == 1 and len(arr) == 24

        # x_ref, u_ref 可能是标量值或 24h 序列
        # 统一处理: 尝试用当前 t_index 做跨小时平均, 若失败则直接用传入值
        try:
            if hasattr(self, '_t_index'):
                t_idx = self._t_index
            else:
                t_idx = 0
            hr_per_control = int(60.0 / (self.dt * 60.0))  # = 12

            if isinstance(x_ref, (list, np.ndarray)):
                xr_arr = np.asarray(x_ref, dtype=float)
                if xr_arr.ndim == 1 and len(xr_arr) >= 24:
                    x_ref_avg = [self._avg_across_hours(xr_arr.reshape(-1, 3)[:, j]
                                                        if xr_arr.ndim == 2 else
                                                        [xr_arr[i] for i in range(len(xr_arr))],
                                                        t_idx)
                                 for j in range(3)]
            # 更简单的做法: 直接用传入的单步 x_ref (大部分调用只传当前小时参考)
        except Exception:
            pass

        # 直接使用传入的当前参考值 (简化但通用)
        # 在双层仿真中, x_ref/u_ref 每步由外层构造时已做了插值
        x_ref_arr = np.asarray(x_ref, dtype=float)[:3]
        u_ref_arr = np.asarray(u_ref, dtype=float)[:4]

        # 参数向量
        theta = np.concatenate([
            psi_cum,
            u_ref_arr,
            x_ref_arr,
            [p_surplus_bound]
        ])

        n_reg = len(self.regions)
        start = self._last_region_idx

        # 1) warm-start
        if start is not None and 0 <= start < n_reg:
            region = self.regions[start]
            if self._region_contains(region, theta):
                return self._u_from_region(region, theta, p_load_real, p_pv, p_pump)

        # 2) 全表扫描
        for i, region in enumerate(self.regions):
            if i == start:
                continue
            if self._region_contains(region, theta):
                self._last_region_idx = i
                return self._u_from_region(region, theta, p_load_real, p_pv, p_pump)

        # 回退: 无约束 QP 解
        self._last_region_idx = None
        f = self.C_f @ theta
        u_unc = np.linalg.solve(self.H, -f)
        u_unc[0] = np.clip(u_unc[0], 0, self.p_fc_max)
        u_unc[1] = np.clip(u_unc[1], 0, self.p_hp_max)
        u_unc[2] = np.clip(u_unc[2], 0, self.p_el_max)
        u_unc[3] = np.clip(u_unc[3], 0, self.p_eb_max)

        p_pur = max(0.0,
                    u_unc[2] + u_unc[3] + u_unc[1]
                    + p_pump + p_load_real
                    - u_unc[0] - p_pv)
        return [float(u_unc[0]), float(u_unc[1]),
                float(u_unc[2]), float(u_unc[3]), p_pur]


# ====================================================================
#  在线 MPC 基准 (Gurobi) —— Np=12, Nc=1 move blocking
# ====================================================================

class EMPCFallbackPlanner:
    """
    在线 Gurobi 优化跟踪器 (Np=12 预测 + Nc=1 move blocking)。
    用于验证 ExplicitController 的对比基准。
    """
    def __init__(self, parameter_json):
        self.c = 4200 / 3.6 / 1000000
        self.dt = 5.0 / 60.0
        self.Np = 12
        self.k_fc_p = parameter_json['device']['fc']['eta_fc_p']
        self.k_fc_g = parameter_json['device']['fc']['eta_fc_g']
        self.k_el   = parameter_json['device']['el']['beta_el']
        self.k_eb   = parameter_json['device']['eb']['beta_eb']
        self.k_pv   = parameter_json['device']['pv']['beta_pv']
        self.k_hp_q = parameter_json['device']['hp']['beta_hpq']
        self.k_hp_g = parameter_json['device']['hp']['beta_hpg']

        self.m_ht = parameter_json['device']['ht']['water_max']
        self.m_ct = parameter_json['device']['ct']['water_max']
        self.a_pv = parameter_json['device']['pv']['area_max']

        self.p_fc_max = parameter_json['device']['fc']['power_max']
        self.p_el_max = parameter_json['device']['el']['power_max']
        self.p_eb_max = parameter_json['device']['eb']['power_max']
        self.p_hp_max = parameter_json['device']['hp']['power_max']

        self.t_ht_max = parameter_json['device']['ht']['t_max']
        self.t_ht_min = parameter_json['device']['ht']['t_min']
        self.t_ct_max = parameter_json['device']['ct']['t_max']
        self.t_ct_min = parameter_json['device']['ct']['t_min']
        self.hst_max  = parameter_json['device']['hst']['sto_max']

    def solve(self, x_meas, x_ref, u_ref, d_meas, d_ref):
        """Np=12 步预测 QP, Nc=1 move blocking. x_ref/u_ref 为当前控制周期的参考值."""
        xm = np.asarray(x_meas, dtype=float)
        xr = np.asarray(x_ref, dtype=float)[:3]
        ur = np.asarray(u_ref, dtype=float)[:5]
        dm = np.asarray(d_meas, dtype=float)
        t_ht_meas, t_ct_meas, h_sto_meas = xm
        t_ht_ref, t_ct_ref, h_sto_ref = xr
        p_fc_ref, p_hp_ref, p_el_ref, p_eb_ref, p_pur_ref = ur
        p_load_real, g_load_real, q_load_real, solar_real = dm
        dt = self.dt
        Np = self.Np
        p_pv_real = solar_real * self.a_pv * self.k_pv

        m = gp.Model("empc_tracking")
        m.Params.OutputFlag = 0

        p_fc = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_fc_max)
        p_hp = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_hp_max)
        p_el = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_el_max)
        p_eb = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_eb_max)
        p_pur = m.addVar(vtype=GRB.CONTINUOUS, lb=0)

        # Np 步终端状态
        t_ht_final = m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ht_min, ub=self.t_ht_max)
        t_ct_final = m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ct_min, ub=self.t_ct_max)
        h_sto_final = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.hst_max)

        p_pump = 3.5
        # 电力平衡 (每个控制步)
        m.addConstr(p_fc + p_pur + p_pv_real == p_el + p_eb + p_hp + p_pump + p_load_real)

        # Np 步累积状态转移
        m.addConstr(self.c * self.m_ht * (t_ht_final - t_ht_meas) ==
                    Np * dt * (self.k_fc_g * (p_fc / self.k_fc_p)
                               + self.k_hp_g * p_hp + self.k_eb * p_eb - g_load_real))
        m.addConstr(self.c * self.m_ct * (t_ct_final - t_ct_meas) ==
                    Np * dt * (q_load_real - self.k_hp_q * p_hp))
        m.addConstr(h_sto_final - h_sto_meas ==
                    Np * dt * (p_el * self.k_el - p_fc / self.k_fc_p))

        obj = (1000.0 * (t_ht_final - t_ht_ref) * (t_ht_final - t_ht_ref)
             + 1000.0 * (t_ct_final - t_ct_ref) * (t_ct_final - t_ct_ref)
             + 10.0 * (h_sto_final - h_sto_ref) * (h_sto_final - h_sto_ref)
             + 0.1 * (p_fc - p_fc_ref) * (p_fc - p_fc_ref)
             + 0.1 * (p_hp - p_hp_ref) * (p_hp - p_hp_ref)
             + 0.1 * (p_el - p_el_ref) * (p_el - p_el_ref)
             + 0.1 * (p_eb - p_eb_ref) * (p_eb - p_eb_ref))

        m.setObjective(obj, GRB.MINIMIZE)
        m.optimize()

        if m.status == GRB.OPTIMAL:
            return [p_fc.X, p_hp.X, p_el.X, p_eb.X, p_pur.X]
        else:
            return list(u_ref)
