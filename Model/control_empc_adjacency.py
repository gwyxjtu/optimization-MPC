"""
Explicit MPC (eMPC) with Region Adjacency Graph warm-start.
基于 Bemporad et al. (Automatica 2002):
    "The explicit linear quadratic regulator for constrained systems"

核心改进: 离线预建邻接图 → 在线沿图局部搜索 (O(跳数), 非全表扫描).
"""
import numpy as np
from itertools import combinations
import gurobipy as gp
from gurobipy import GRB


class ExplicitControllerAdjacency:
    """eMPC 控制器 — 带区域邻接图热启动."""

    def __init__(self, parameter_json):
        self._read_params(parameter_json)
        self._build_qp_matrices()
        self._solve_mp_qp_offline()
        self._build_adjacency_graph()
        self._last_region_idx = None

    def _read_params(self, pj):
        self.c = 4200 / 3.6 / 1000000
        self.dt = 5.0 / 60.0
        self.Np = 12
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

    def _build_qp_matrices(self):
        dt = self.dt
        Np = self.Np
        n_u, n_x, n_theta = 4, 3, 11
        alpha_ht = dt / (self.c * self.m_ht)
        alpha_ct = dt / (self.c * self.m_ct)
        B_u = np.array([
            [alpha_ht * self.k_fc_g / self.k_fc_p, alpha_ht * self.k_hp_g, 0.0, alpha_ht * self.k_eb],
            [0.0, -alpha_ct * self.k_hp_q, 0.0, 0.0],
            [-dt / self.k_fc_p, 0.0, dt * self.k_el, 0.0]
        ])
        self.B_u = B_u
        B_cum = Np * B_u
        Q = np.diag([1000.0, 1000.0, 10.0])
        R = np.diag([0.1, 0.1, 0.1, 0.1])
        self.Q_weight = Q
        self.R_weight = R
        self.H = 2.0 * (B_cum.T @ Q @ B_cum + R)
        self.C_f = np.zeros((n_u, n_theta))
        self.C_f[:, 0:3] = 2.0 * B_cum.T @ Q
        self.C_f[:, 3:7] = -2.0 * R
        self.C_f[:, 7:10] = -2.0 * B_cum.T @ Q
        u_max = np.array([self.p_fc_max, self.p_hp_max, self.p_el_max, self.p_eb_max])
        u_min = np.zeros(n_u)
        x_max = np.array([self.t_ht_max, self.t_ct_max, self.hst_max])
        x_min = np.array([self.t_ht_min, self.t_ct_min, 0.0])
        pb_row = np.array([1.0, -1.0, -1.0, -1.0])
        self.G_ineq = np.vstack([np.eye(n_u), -np.eye(n_u), B_cum, -B_cum, pb_row[np.newaxis, :]])
        self.w_ineq = np.concatenate([u_max, -u_min, x_max, -x_min, [0.0]])
        n_c = n_u * 2 + n_x * 2 + 1
        self.S_ineq = np.zeros((n_c, n_theta))
        self.S_ineq[8:11, 0:3] = -np.eye(n_x)
        self.S_ineq[11:14, 0:3] = np.eye(n_x)
        self.S_ineq[14, 10] = 1.0
        self.n_constraints = n_c
        self.n_u = n_u
        self.n_theta = n_theta

    def _solve_mp_qp_offline(self):
        H, G, w, S, C_f = self.H, self.G_ineq, self.w_ineq, self.S_ineq, self.C_f
        n_u, n_c = self.n_u, self.n_constraints
        conflicting_pairs = [(0, 4), (1, 5), (2, 6), (3, 7), (8, 11), (9, 12), (10, 13)]
        self.regions = []
        for k in range(n_u + 1):
            for active_tuple in combinations(range(n_c), k):
                active = list(active_tuple)
                skip = any(a in active and b in active for a, b in conflicting_pairs)
                if skip: continue
                inactive = [i for i in range(n_c) if i not in active]
                n_a = len(active)
                if n_a > 0:
                    G_a = G[active, :]
                    M = np.block([[H, G_a.T], [G_a, np.zeros((n_a, n_a))]])
                else:
                    M = H.copy()
                if np.linalg.matrix_rank(M, tol=1e-10) < M.shape[0]:
                    continue
                try:
                    M_inv = np.linalg.inv(M)
                except np.linalg.LinAlgError:
                    continue
                if n_a > 0:
                    S_a, w_a = S[active, :], w[active]
                    P = np.vstack([-C_f, S_a])
                    q = np.concatenate([np.zeros(n_u), w_a])
                else:
                    P, q = -C_f.copy(), np.zeros(n_u)
                sol_slope = M_inv @ P
                sol_intercept = M_inv @ q
                F_u = sol_slope[:n_u, :]
                g_u = sol_intercept[:n_u]
                A_parts, b_parts = [], []
                if n_a > 0:
                    F_lambda = sol_slope[n_u:, :]
                    g_lambda = sol_intercept[n_u:]
                    A_parts.append(-F_lambda)
                    b_parts.append(g_lambda)
                if len(inactive) > 0:
                    G_i = G[inactive, :]
                    S_i = S[inactive, :]
                    w_i = w[inactive]
                    A_parts.append(G_i @ F_u - S_i)
                    b_parts.append(w_i - G_i @ g_u)
                A_region = np.vstack(A_parts) if A_parts else np.zeros((0, self.n_theta))
                b_region = np.concatenate(b_parts) if b_parts else np.zeros(0)
                self.regions.append({
                    'active_set': set(active),
                    'inactive_set': set(inactive),
                    'F_u': F_u, 'g_u': g_u,
                    'A_region': A_region, 'b_region': b_region,
                })
        self.regions.sort(key=lambda r: len(r['active_set']))
        print(f"[eMPC-邻接图] Np={self.Np}, {len(self.regions)} 个临界区域")

    # ========== 核心: 构建区域邻接图 ==========
    def _build_adjacency_graph(self):
        """
        构建区域邻接图 (Bemporad 2002, Section 4).

        两个区域「相邻」↔ 活跃集恰好相差 1 个约束.
        对每个区域, neighbors[constraint_c] = adjacent_region_idx.

        离线开销: O(n_regions^2) 但有 frozenset 哈希加速.
        """
        n_reg = len(self.regions)

        # frozenset(active_set) → region_idx
        self._active_to_idx = {}
        for i, r in enumerate(self.regions):
            self._active_to_idx[frozenset(r['active_set'])] = i

        for i, region in enumerate(self.regions):
            neighbors = {}

            # A) 非活跃约束 → 活跃: 约束 c 从 inactive 转入 active
            for c in region['inactive_set']:
                new_active = region['active_set'] | {c}
                j = self._active_to_idx.get(frozenset(new_active))
                if j is not None:
                    neighbors[c] = j

            # B) 活跃约束 → 不活跃: 约束 c 从 active 转出 (λ 符号翻转)
            for c in region['active_set']:
                new_active = region['active_set'] - {c}
                j = self._active_to_idx.get(frozenset(new_active))
                if j is not None:
                    neighbors[c] = j

            region['neighbors'] = neighbors

        avg_deg = np.mean([len(r['neighbors']) for r in self.regions])
        max_deg = max(len(r['neighbors']) for r in self.regions)
        print(f"[邻接图] 平均度={avg_deg:.1f}, 最大度={max_deg}, "
              f"总边={(avg_deg*n_reg)/2:.0f}")

    # ========== 在线查表 — 邻接图局部搜索 ==========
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
        p_pur = max(0.0, u_opt[2] + u_opt[3] + u_opt[1] + p_pump + p_load_real - u_opt[0] - p_pv)
        return [float(u_opt[0]), float(u_opt[1]), float(u_opt[2]), float(u_opt[3]), p_pur]

    def _row_to_constraint(self, region, row_idx):
        """将 A_region 的行号映射回原始约束号."""
        active_sorted = sorted(region['active_set'])
        inactive_sorted = sorted(region['inactive_set'])
        n_a = len(active_sorted)
        if row_idx < n_a:
            return active_sorted[row_idx]
        else:
            return inactive_sorted[row_idx - n_a]

    def _adjacency_guided_search(self, theta, start_idx, max_hops=50):
        """
        从 start_idx 出发沿邻接图搜索.

        每步: 检查 A_region @ θ <= b_region.
        若违反: 找出最违反的行 → 对应的约束 c → neighbors[c] → 跳转.
        """
        idx = start_idx
        visited = set()
        for _hop in range(max_hops):
            if idx in visited:
                break
            visited.add(idx)
            region = self.regions[idx]
            if self._region_contains(region, theta):
                self._last_region_idx = idx
                return region
            A = region['A_region']
            b = region['b_region']
            if len(b) == 0:
                break
            residuals = A @ theta - b
            worst_row = int(np.argmax(residuals))
            violated_c = self._row_to_constraint(region, worst_row)
            next_idx = region['neighbors'].get(violated_c)
            if next_idx is None or next_idx == idx:
                break
            idx = next_idx
        return None

    def _build_theta(self, x_meas, x_ref, u_ref, d_meas):
        p_load_real, g_load_real, q_load_real, solar_real = d_meas
        dt, Np = self.dt, self.Np
        b_d = np.array([
            -dt / (self.c * self.m_ht) * g_load_real,
            dt / (self.c * self.m_ct) * q_load_real, 0.0
        ])
        psi_cum = np.array(x_meas) + Np * b_d
        p_pv = solar_real * self.a_pv * self.k_pv
        p_pump = 3.5
        xr = np.asarray(x_ref, dtype=float)[:3]
        ur = np.asarray(u_ref, dtype=float)[:4]
        theta = np.concatenate([psi_cum, ur, xr, [p_load_real + p_pump - p_pv]])
        return theta, p_load_real, p_pv, p_pump

    def solve(self, x_meas, x_ref, u_ref, d_meas, d_ref):
        theta, p_load_real, p_pv, p_pump = self._build_theta(
            x_meas, x_ref, u_ref, d_meas)
        n_reg = len(self.regions)
        start = self._last_region_idx

        # 1) 邻接图导向搜索
        if start is not None and 0 <= start < n_reg:
            region = self._adjacency_guided_search(theta, start)
            if region is not None:
                return self._u_from_region(region, theta, p_load_real, p_pv, p_pump)

        # 2) 回退: 全表扫描
        for i, region in enumerate(self.regions):
            if self._region_contains(region, theta):
                self._last_region_idx = i
                return self._u_from_region(region, theta, p_load_real, p_pv, p_pump)

        # 3) 无约束 QP
        self._last_region_idx = None
        f = self.C_f @ theta
        u_unc = np.linalg.solve(self.H, -f)
        u_unc[0] = np.clip(u_unc[0], 0, self.p_fc_max)
        u_unc[1] = np.clip(u_unc[1], 0, self.p_hp_max)
        u_unc[2] = np.clip(u_unc[2], 0, self.p_el_max)
        u_unc[3] = np.clip(u_unc[3], 0, self.p_eb_max)
        p_pur = max(0.0, u_unc[2] + u_unc[3] + u_unc[1] + p_pump + p_load_real - u_unc[0] - p_pv)
        return [float(u_unc[0]), float(u_unc[1]), float(u_unc[2]), float(u_unc[3]), p_pur]


class EMPCFallbackPlanner:
    """在线 Gurobi MPC 基准."""
    def __init__(self, pj):
        self.c = 4200 / 3.6 / 1000000
        self.dt = 5.0 / 60.0
        self.Np = 12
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

    def solve(self, x_meas, x_ref, u_ref, d_meas, d_ref):
        xm = np.array(x_meas, float); xr = np.array(x_ref, float)[:3]
        ur = np.array(u_ref, float)[:5]; dm = np.array(d_meas, float)
        dt, Np = self.dt, self.Np
        p_pv = dm[3] * self.a_pv * self.k_pv
        m = gp.Model("empc"); m.Params.OutputFlag = 0
        p_fc = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_fc_max)
        p_hp = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_hp_max)
        p_el = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_el_max)
        p_eb = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_eb_max)
        p_pur = m.addVar(vtype=GRB.CONTINUOUS, lb=0)
        tf = m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ht_min, ub=self.t_ht_max)
        cf = m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ct_min, ub=self.t_ct_max)
        hf = m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.hst_max)
        m.addConstr(p_fc + p_pur + p_pv == p_el + p_eb + p_hp + 3.5 + dm[0])
        m.addConstr(self.c * self.m_ht * (tf - xm[0]) ==
                    Np * dt * (self.k_fc_g * (p_fc / self.k_fc_p) + self.k_hp_g * p_hp + self.k_eb * p_eb - dm[1]))
        m.addConstr(self.c * self.m_ct * (cf - xm[1]) == Np * dt * (dm[2] - self.k_hp_q * p_hp))
        m.addConstr(hf - xm[2] == Np * dt * (p_el * self.k_el - p_fc / self.k_fc_p))
        obj = (1000*(tf-xr[0])**2 + 1000*(cf-xr[1])**2 + 10*(hf-xr[2])**2 +
               0.1*(p_fc-ur[0])**2 + 0.1*(p_hp-ur[1])**2 +
               0.1*(p_el-ur[2])**2 + 0.1*(p_eb-ur[3])**2)
        m.setObjective(obj, GRB.MINIMIZE); m.optimize()
        return [p_fc.X, p_hp.X, p_el.X, p_eb.X, p_pur.X] if m.status == GRB.OPTIMAL else list(ur)
