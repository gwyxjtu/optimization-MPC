"""
Upper-layer State-based Economic Dispatch (MILP).
24h horizon, 1h time step, with binary mode-selection for each device unit.

Each heat-producing device has mutually exclusive binary modes:
  - z_*_ht:  heat -> hot water tank (储热)
  - z_*_de:  heat -> direct to load  (直供/供热)
  Constraint:  z_*_ht + z_*_de <= 1   (both 0 = off)

HP additionally has a cooling mode:
  - z_hp_c:  cold -> cold water tank  (制冷)
  Constraint:  z_hp_ht + z_hp_de + z_hp_c <= 1

Reference: heatOpIntraday's state-based control (Emerson style),
           where z_ht/z_de encode device routing.

Thermal buses (updated):
  Tank:  c*m_ht*(t_ht - t_ht_prev) = sum g_device_ht - g_ht_out
  Load:  g_load = sum g_device_de + g_ht_out
  g_ht_out >= 0, bounded by available thermal energy and max heat exchange rate.
"""
import json
import numpy as np
import gurobipy as gp
from gurobipy import GRB


class UpperMILP:

    def __init__(self, config_path):
        with open(config_path, "rb") as f:
            self.pj = json.load(f)
        self._read_params()

    def _read_params(self):
        pj = self.pj
        self.c = 4200.0 / 3.6 / 1000000  # kWh / (kg-C)

        self.k_fc_p = pj['device']['fc']['eta_fc_p']
        self.k_fc_g = pj['device']['fc']['eta_fc_g']
        self.k_el   = pj['device']['el']['beta_el']
        self.k_eb   = pj['device']['eb']['beta_eb']
        self.k_hp_g = pj['device']['hp']['beta_hpg']
        self.k_hp_q = pj['device']['hp']['beta_hpq']
        self.k_pv   = pj['device']['pv']['beta_pv']

        self.p_fc_max = pj['device']['fc']['power_max']
        self.p_el_max = pj['device']['el']['power_max']
        self.p_eb_max = pj['device']['eb']['power_max']
        self.p_hp_max = pj['device']['hp']['power_max']
        self.m_ht     = pj['device']['ht']['water_max']
        self.m_ct     = pj['device']['ct']['water_max']
        self.a_pv     = pj['device']['pv']['area_max']
        self.hst_max  = pj['device']['hst']['sto_max']

        self.t_ht_max = pj['device']['ht']['t_max']
        self.t_ht_min = pj['device']['ht']['t_min']
        self.t_ct_max = pj['device']['ct']['t_max']
        self.t_ct_min = pj['device']['ct']['t_min']
        self.slack_ht   = pj['device']['ht']['end_slack']
        self.slack_ct   = pj['device']['ct']['end_slack']
        self.slack_hsto = pj['device']['hst']['end_slack']

        self.lambda_ele = pj['price']['ele_TOU_price']
        self.h_price = pj['price']['hydrogen_price']

        self.p_pump = 3.5
        self.T = 24

        # Tank discharge max heat exchange rate (kW), ~500 kW for 100t tank
        self.g_ht_out_max = 500.0

    def solve(self, load_profile, init_storage, verbose=True):
        T = self.T

        p_load_arr = np.asarray(load_profile['p_load'], dtype=float)[:T]
        g_load_arr = np.asarray(load_profile['g_load'], dtype=float)[:T]
        q_load_arr = np.asarray(load_profile['q_load'], dtype=float)[:T]
        solar_arr  = np.asarray(load_profile['solar'],  dtype=float)[:T]

        t_ht_0  = float(init_storage['t_ht'])
        t_ct_0  = float(init_storage['t_ct'])
        h_sto_0 = float(init_storage['h_sto'])

        p_pv_avail = solar_arr * self.a_pv * self.k_pv

        # ================================================================
        m = gp.Model("upper_milp")
        if not verbose:
            m.Params.OutputFlag = 0
        m.Params.MIPGap = 0.01
        m.Params.TimeLimit = 300

        # Big-M constants (max possible heat outputs from each device)
        M_g_fc = self.k_fc_g * (self.p_fc_max / self.k_fc_p)
        M_g_hp = self.k_hp_g * self.p_hp_max
        M_q_hp = self.k_hp_q * self.p_hp_max
        M_g_eb = self.k_eb   * self.p_eb_max
        M_p_fc = self.p_fc_max
        M_p_hp = self.p_hp_max
        M_p_el = self.p_el_max
        M_p_eb = self.p_eb_max

        # ========================
        #  Binary variables: device mode selection
        # ========================
        # FC: 储热 / 直供
        z_fc_ht = [m.addVar(vtype=GRB.BINARY, name=f"z_fc_ht[{t}]") for t in range(T)]
        z_fc_de = [m.addVar(vtype=GRB.BINARY, name=f"z_fc_de[{t}]") for t in range(T)]
        # HP: heat routing (储热 / 直供) + independent cooling (制冷)
        z_hp_ht = [m.addVar(vtype=GRB.BINARY, name=f"z_hp_ht[{t}]") for t in range(T)]
        z_hp_de = [m.addVar(vtype=GRB.BINARY, name=f"z_hp_de[{t}]") for t in range(T)]
        z_hp_c  = [m.addVar(vtype=GRB.BINARY, name=f"z_hp_c[{t}]")  for t in range(T)]
        z_hp_on = [m.addVar(vtype=GRB.BINARY, name=f"z_hp_on[{t}]") for t in range(T)]  # HP unit ON
        # EB: 储热 / 直供
        z_eb_ht = [m.addVar(vtype=GRB.BINARY, name=f"z_eb_ht[{t}]") for t in range(T)]
        z_eb_de = [m.addVar(vtype=GRB.BINARY, name=f"z_eb_de[{t}]") for t in range(T)]
        # EL: simple ON/OFF
        z_el    = [m.addVar(vtype=GRB.BINARY, name=f"z_el[{t}]")    for t in range(T)]

        # ========================
        #  Continuous: power
        # ========================
        p_fc  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_fc_max, name=f"p_fc[{t}]")  for t in range(T)]
        p_hp  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_hp_max, name=f"p_hp[{t}]")  for t in range(T)]
        p_el  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_el_max, name=f"p_el[{t}]")  for t in range(T)]
        p_eb  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.p_eb_max, name=f"p_eb[{t}]")  for t in range(T)]
        p_pur = [m.addVar(vtype=GRB.CONTINUOUS, lb=0,                        name=f"p_pur[{t}]") for t in range(T)]
        p_pv  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=p_pv_avail[t],      name=f"p_pv[{t}]")  for t in range(T)]

        # ========================
        #  Continuous: thermal — split into storage vs direct
        # ========================
        # FC heat
        g_fc_ht = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_fc_ht[{t}]") for t in range(T)]
        g_fc_de = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_fc_de[{t}]") for t in range(T)]
        g_fc    = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_fc[{t}]")    for t in range(T)]
        # HP heat
        g_hp_ht = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_hp_ht[{t}]") for t in range(T)]
        g_hp_de = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_hp_de[{t}]") for t in range(T)]
        g_hp    = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_hp[{t}]")    for t in range(T)]
        # HP cold
        q_hp    = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"q_hp[{t}]")    for t in range(T)]
        # EB heat
        g_eb_ht = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_eb_ht[{t}]") for t in range(T)]
        g_eb_de = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_eb_de[{t}]") for t in range(T)]
        g_eb    = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"g_eb[{t}]")    for t in range(T)]

        # Tank discharge (tank -> load)
        g_ht_out = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.g_ht_out_max,
                             name=f"g_ht_out[{t}]") for t in range(T)]

        # ========================
        #  Continuous: H2
        # ========================
        h_el  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"h_el[{t}]")  for t in range(T)]
        h_fc  = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"h_fc[{t}]")  for t in range(T)]
        h_pur = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, name=f"h_pur[{t}]") for t in range(T)]
        h_sto = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.hst_max,    name=f"h_sto[{t}]") for t in range(T)]

        # ========================
        #  Continuous: storage states
        # ========================
        t_ht = [m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ht_min, ub=self.t_ht_max,
                         name=f"t_ht[{t}]") for t in range(T)]
        t_ct = [m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ct_min, ub=self.t_ct_max,
                         name=f"t_ct[{t}]") for t in range(T)]
        t_ht_prev = [m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ht_min, ub=self.t_ht_max,
                              name=f"t_ht_prev[{t}]") for t in range(T)]
        t_ct_prev = [m.addVar(vtype=GRB.CONTINUOUS, lb=self.t_ct_min, ub=self.t_ct_max,
                              name=f"t_ct_prev[{t}]") for t in range(T)]
        h_sto_prev = [m.addVar(vtype=GRB.CONTINUOUS, lb=0, ub=self.hst_max,
                               name=f"h_sto_prev[{t}]") for t in range(T)]

        # ========================
        #  Initial state & chaining
        # ========================
        m.addConstr(t_ht_prev[0] == t_ht_0)
        m.addConstr(t_ct_prev[0] == t_ct_0)
        m.addConstr(h_sto_prev[0] == h_sto_0)
        for t in range(T - 1):
            m.addConstr(t_ht_prev[t + 1] == t_ht[t])
            m.addConstr(t_ct_prev[t + 1] == t_ct[t])
            m.addConstr(h_sto_prev[t + 1] == h_sto[t])

        # End-of-horizon slack
        m.addConstr(t_ht[T - 1] >= t_ht_0 * (1 - self.slack_ht))
        m.addConstr(t_ht[T - 1] <= t_ht_0 * (1 + self.slack_ht))
        m.addConstr(t_ct[T - 1] >= t_ct_0 * (1 - self.slack_ct))
        m.addConstr(t_ct[T - 1] <= t_ct_0 * (1 + self.slack_ct))
        m.addConstr(h_sto[T - 1] >= h_sto_0 * (1 - self.slack_hsto))
        m.addConstr(h_sto[T - 1] <= h_sto_0 * (1 + self.slack_hsto))

        # ========================
        #  Per-timestep constraints
        # ========================
        P_FC_min = 0.15 * self.p_fc_max
        P_HP_min = 0.10 * self.p_hp_max
        P_EL_min = 0.20 * self.p_el_max
        P_EB_min = 0.10 * self.p_eb_max

        for t in range(T):
            # ---- Binary mutual exclusion (state-based mode selection) ----
            # FC, EB: 储热 / 直供 are mutually exclusive
            m.addConstr(z_fc_ht[t] + z_fc_de[t] <= 1)
            m.addConstr(z_eb_ht[t] + z_eb_de[t] <= 1)
            # HP: heat routing (储/供) are mutually exclusive; cooling is independent
            m.addConstr(z_hp_ht[t] + z_hp_de[t] <= 1)
            # HP ON linkage: z_hp_on = 1 iff any HP mode is active
            m.addConstr(z_hp_ht[t] <= z_hp_on[t])
            m.addConstr(z_hp_de[t] <= z_hp_on[t])
            m.addConstr(z_hp_c[t]  <= z_hp_on[t])
            m.addConstr(z_hp_ht[t] + z_hp_de[t] + z_hp_c[t] >= z_hp_on[t])

            # Device ON indicator
            z_fc_on = z_fc_ht[t] + z_fc_de[t]
            z_eb_on = z_eb_ht[t] + z_eb_de[t]

            # ---- Power bounds (Big-M upper + min-load lower) ----
            m.addConstr(p_fc[t] <= z_fc_on * M_p_fc)
            m.addConstr(p_fc[t] >= z_fc_on * P_FC_min)
            m.addConstr(p_hp[t] <= z_hp_on[t] * M_p_hp)
            m.addConstr(p_hp[t] >= z_hp_on[t] * P_HP_min)
            m.addConstr(p_el[t] <= z_el[t] * M_p_el)
            m.addConstr(p_el[t] >= z_el[t] * P_EL_min)
            m.addConstr(p_eb[t] <= z_eb_on * M_p_eb)
            m.addConstr(p_eb[t] >= z_eb_on * P_EB_min)

            # ---- Device efficiency (total outputs) ----
            m.addConstr(p_fc[t] == self.k_fc_p * h_fc[t])
            m.addConstr(g_fc[t] == self.k_fc_g * h_fc[t])
            m.addConstr(h_el[t] == self.k_el * p_el[t])
            m.addConstr(g_hp[t] == self.k_hp_g * p_hp[t])
            m.addConstr(q_hp[t] == self.k_hp_q * p_hp[t])
            m.addConstr(g_eb[t] == self.k_eb * p_eb[t])

            # ---- Heat routing: binary -> flow direction (Big-M) ----
            m.addConstr(g_fc_ht[t] <= z_fc_ht[t] * M_g_fc)
            m.addConstr(g_fc_de[t] <= z_fc_de[t] * M_g_fc)
            m.addConstr(g_fc[t] == g_fc_ht[t] + g_fc_de[t])

            m.addConstr(g_hp_ht[t] <= z_hp_ht[t] * M_g_hp)
            m.addConstr(g_hp_de[t] <= z_hp_de[t] * M_g_hp)
            # Routed heat <= total heat (allow waste when cooling-only)
            m.addConstr(g_hp_ht[t] + g_hp_de[t] <= g_hp[t])
            m.addConstr(q_hp[t] <= z_hp_c[t] * M_q_hp)

            m.addConstr(g_eb_ht[t] <= z_eb_ht[t] * M_g_eb)
            m.addConstr(g_eb_de[t] <= z_eb_de[t] * M_g_eb)
            m.addConstr(g_eb[t] == g_eb_ht[t] + g_eb_de[t])

            # ---- Electric balance ----
            m.addConstr(
                p_fc[t] + p_pur[t] + p_pv[t]
                == p_el[t] + p_eb[t] + p_hp[t] + self.p_pump + p_load_arr[t]
            )

            # ---- Thermal balance (split: tank vs direct) ----
            # Tank:  c*m_ht*(t_ht - t_ht_prev) = sum g_*_ht - g_ht_out
            m.addConstr(
                self.c * self.m_ht * (t_ht[t] - t_ht_prev[t])
                == g_fc_ht[t] + g_hp_ht[t] + g_eb_ht[t] - g_ht_out[t]
            )
            # Direct:  g_load = sum g_*_de + g_ht_out
            m.addConstr(
                g_load_arr[t]
                == g_fc_de[t] + g_hp_de[t] + g_eb_de[t] + g_ht_out[t]
            )

            # Tank discharge cannot exceed available thermal energy
            m.addConstr(
                g_ht_out[t] <= self.c * self.m_ht * (t_ht_prev[t] - self.t_ht_min)
            )

            # ---- Cooling balance ----
            m.addConstr(
                self.c * self.m_ct * (t_ct[t] - t_ct_prev[t]) + q_hp[t]
                == q_load_arr[t]
            )

            # ---- Hydrogen balance ----
            m.addConstr(
                h_sto[t] - h_sto_prev[t] == h_pur[t] + h_el[t] - h_fc[t]
            )

            # ---- PV curtailment ----
            m.addConstr(p_pv[t] <= p_pv_avail[t])

        # ========================
        #  Objective: minimize OPEX
        # ========================
        obj = gp.quicksum(
            self.lambda_ele[t] * p_pur[t] + self.h_price * h_pur[t]
            for t in range(T)
        )
        m.setObjective(obj, GRB.MINIMIZE)

        # ========================
        #  Solve
        # ========================
        m.optimize()
        status = m.Status
        if verbose:
            print(f"\n[UpperMILP] Solver status: {status}")
            if status == GRB.OPTIMAL:
                print(f"[UpperMILP] Optimal cost: {m.ObjVal:.2f} yuan")
            elif status == GRB.TIME_LIMIT:
                print(f"[UpperMILP] Time limit, best bound: {m.ObjBound:.2f}")

        if status not in (GRB.OPTIMAL, GRB.SUBOPTIMAL, GRB.TIME_LIMIT):
            if verbose:
                print(f"[UpperMILP] WARNING: status={status}")
            return None

        # ========================
        #  Extract results
        # ========================
        def _v(vlist):
            return [v.X for v in vlist]

        def _bz(vlist):
            return [int(round(v.X)) for v in vlist]

        result = {
            # Binary modes
            'z_fc_ht': _bz(z_fc_ht), 'z_fc_de': _bz(z_fc_de),
            'z_hp_ht': _bz(z_hp_ht), 'z_hp_de': _bz(z_hp_de), 'z_hp_c': _bz(z_hp_c), 'z_hp_on': _bz(z_hp_on),
            'z_eb_ht': _bz(z_eb_ht), 'z_eb_de': _bz(z_eb_de),
            'z_el':    _bz(z_el),
            # Device-level ON (derived)
            'z_fc_on': [int(z_fc_ht[t].X + z_fc_de[t].X) for t in range(T)],
            'z_hp_on': [int(z_hp_on[t].X) for t in range(T)],
            'z_eb_on': [int(z_eb_ht[t].X + z_eb_de[t].X) for t in range(T)],
            # Power
            'p_fc': _v(p_fc), 'p_hp': _v(p_hp), 'p_el': _v(p_el), 'p_eb': _v(p_eb),
            'p_pur': _v(p_pur), 'p_pv': _v(p_pv),
            # Thermal — total & split
            'g_fc':    _v(g_fc),    'g_fc_ht': _v(g_fc_ht), 'g_fc_de': _v(g_fc_de),
            'g_hp':    _v(g_hp),    'g_hp_ht': _v(g_hp_ht), 'g_hp_de': _v(g_hp_de),
            'g_eb':    _v(g_eb),    'g_eb_ht': _v(g_eb_ht), 'g_eb_de': _v(g_eb_de),
            'q_hp':    _v(q_hp),
            'g_ht_out': _v(g_ht_out),
            # H2
            'h_fc': _v(h_fc), 'h_el': _v(h_el), 'h_pur': _v(h_pur),
            # Storage
            't_ht': _v(t_ht), 't_ct': _v(t_ct), 'h_sto': _v(h_sto),
            'obj': m.ObjVal,
        }
        return result
