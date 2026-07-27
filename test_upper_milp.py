"""
Test script for UpperMILP — State-based Economic Dispatch with binary mode routing.

Each heat-producing device has: z_*_ht (to tank) / z_*_de (to load),
mutually exclusive like heatOpIntraday.
"""
import os, sys, json
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from Model.upper_milp import UpperMILP


def generate_profiles():
    T = 24
    hours = np.arange(T, dtype=float)
    rs = np.random.RandomState

    p_load = 200.0 + 80.0 * np.sin(np.pi * (hours - 6) / 12) ** 2
    p_load = np.where((hours >= 18) & (hours < 22), p_load + 60, p_load)
    p_load = np.maximum(p_load, 150.0)
    p_load += rs(42).normal(0, 8, T)
    p_load = np.clip(p_load, 100, None)

    g_load = 350.0 - 180.0 * np.sin(np.pi * (hours - 3) / 12) ** 2
    g_load = np.where((hours >= 21) | (hours < 5), g_load + 40, g_load)
    g_load += rs(43).normal(0, 12, T)
    g_load = np.clip(g_load, 100, None)

    q_load = 180.0 + 120.0 * np.sin(np.pi * (hours - 5) / 14) ** 2
    q_load = np.where((hours >= 11) & (hours <= 16), q_load + 50, q_load)
    q_load += rs(44).normal(0, 10, T)
    q_load = np.clip(q_load, 80, None)

    solar = 0.75 * np.maximum(0, np.sin(np.pi * (hours - 5.5) / 11)) ** 1.5
    solar += rs(45).normal(0, 0.02, T)
    solar = np.clip(solar, 0, None)

    return {
        'p_load': list(p_load), 'g_load': list(g_load),
        'q_load': list(q_load), 'solar': list(solar),
    }


def mode_label(z_ht, z_de, z_c=None):
    """Return mode char for a device given its binary arrays at time t."""
    if z_c is not None and z_c:
        return " 冷"
    if z_ht:
        return " 储"
    if z_de:
        return " 供"
    return " —"


def print_schedule(result):
    T = 24
    header = (f"{'Hr':>2s} | {'FC':>4s} {'HP':>4s} {'EB':>4s} {'EL':>3s} | "
              f"{'pFC':>6s} {'pHP':>6s} {'pEB':>6s} | "
              f"{'gFCde':>7s} {'gHPde':>7s} {'gEBde':>7s} {'gHTout':>7s} | "
              f"{'gFCh':>7s} {'gHPh':>7s} {'gEBh':>7s} | "
              f"{'tHT':>6s} {'tCT':>6s} {'hSto':>6s}")
    sep = "-" * len(header)
    print("\n" + sep)
    print("UPPER-MILP 24h -- State-based Mode (储/供/冷/关)")
    print(sep)
    print(header)
    print(sep)
    for t in range(T):
        fc_m = mode_label(result['z_fc_ht'][t], result['z_fc_de'][t])
        hp_m = mode_label(result['z_hp_ht'][t], result['z_hp_de'][t], result['z_hp_c'][t])
        eb_m = mode_label(result['z_eb_ht'][t], result['z_eb_de'][t])
        el_m = "开" if result['z_el'][t] else "关"
        print(f"{t:2d} | {fc_m:>4s} {hp_m:>4s} {eb_m:>4s} {el_m:>3s} | "
              f"{result['p_fc'][t]:6.1f} {result['p_hp'][t]:6.1f} {result['p_eb'][t]:6.1f} | "
              f"{result['g_fc_de'][t]:7.1f} {result['g_hp_de'][t]:7.1f} "
              f"{result['g_eb_de'][t]:7.1f} {result['g_ht_out'][t]:7.1f} | "
              f"{result['g_fc_ht'][t]:7.1f} {result['g_hp_ht'][t]:7.1f} "
              f"{result['g_eb_ht'][t]:7.1f} | "
              f"{result['t_ht'][t]:6.2f} {result['t_ct'][t]:6.2f} {result['h_sto'][t]:6.2f}")
    print(sep)

    print(f"\nDevice ON hours:")
    print(f"  FC: 储={sum(result['z_fc_ht'])}h  供={sum(result['z_fc_de'])}h")
    print(f"  HP: 储={sum(result['z_hp_ht'])}h  供={sum(result['z_hp_de'])}h  冷={sum(result['z_hp_c'])}h")
    print(f"  EB: 储={sum(result['z_eb_ht'])}h  供={sum(result['z_eb_de'])}h")
    print(f"  EL: {sum(result['z_el'])}h")
    print(f"Total grid: {sum(result['p_pur']):.1f} kWh  |  H2 purchased: {sum(result['h_pur']):.3f} kg")
    print(f"Objective (OPEX): {result['obj']:.2f} yuan")


def plot_results(result, profiles, config):
    hours = np.arange(24)
    plt.rcParams['font.sans-serif'] = ['Heiti TC', 'PingFang HK', 'Arial Unicode MS', 'SimHei', 'sans-serif']
    plt.rcParams['axes.unicode_minus'] = False

    fig, axes = plt.subplots(3, 2, figsize=(14, 12))

    # Panel 1: Binary MODE heatmap (0=off, 1=储, 2=供, 3=冷)
    ax = axes[0, 0]
    fc_arr = np.array(result['z_fc_ht']) * 1 + np.array(result['z_fc_de']) * 2
    hp_arr = (np.array(result['z_hp_ht']) * 1 + np.array(result['z_hp_de']) * 2
              + np.array(result['z_hp_c']) * 3)
    eb_arr = np.array(result['z_eb_ht']) * 1 + np.array(result['z_eb_de']) * 2
    el_arr = np.array(result['z_el']) * 1
    data = np.row_stack([fc_arr, hp_arr, eb_arr, el_arr])
    ax.imshow(data, aspect='auto', cmap='Set3', vmin=0, vmax=3)
    ax.set_yticks([0, 1, 2, 3])
    ax.set_yticklabels(['FC', 'HP', 'EB', 'EL'])
    ax.set_xticks(range(0, 24, 3))
    ax.set_title('Device MODE  0=off  1=储热  2=直供  3=制冷')

    # Panel 2: Power
    ax = axes[0, 1]
    ax.fill_between(hours, 0, result['p_pur'], alpha=0.3, color='gray', label='Grid')
    ax.fill_between(hours, 0, result['p_pv'], alpha=0.3, color='gold', label='PV')
    ax.plot(hours, result['p_fc'], 'b-o', ms=4, label='FC')
    ax.plot(hours, result['p_hp'], 'g-s', ms=4, label='HP')
    ax.plot(hours, result['p_el'], 'c-^', ms=4, label='EL')
    ax.plot(hours, result['p_eb'], 'r-D', ms=4, label='EB')
    ax.plot(hours, profiles['p_load'], 'k--', lw=2, label='Load')
    ax.set_ylabel('Power (kW)'); ax.set_title('Electric Dispatch')
    ax.legend(loc='upper left', fontsize=7, ncol=2); ax.grid(True, alpha=0.3)

    # Panel 3: Heat DIRECT to load
    ax = axes[1, 0]
    ax.fill_between(hours, 0, result['g_fc_de'], alpha=0.4, color='blue', label='FC direct')
    ax.fill_between(hours, 0, result['g_hp_de'], alpha=0.4, color='green', label='HP direct')
    ax.fill_between(hours, 0, result['g_eb_de'], alpha=0.4, color='red', label='EB direct')
    ax.fill_between(hours, 0, result['g_ht_out'], alpha=0.5, color='orange', label='Tank->Load')
    ax.plot(hours, profiles['g_load'], 'k--', lw=2, label='Thermal Load')
    ax.set_ylabel('kW'); ax.set_title('Heat to LOAD (直供 + 罐放热)')
    ax.legend(fontsize=7); ax.grid(True, alpha=0.3)

    # Panel 4: Heat STORAGE + tank temp
    ax = axes[1, 1]
    ax.fill_between(hours, 0, result['g_fc_ht'], alpha=0.4, color='blue', label='FC 储热')
    ax.fill_between(hours, 0, result['g_hp_ht'], alpha=0.4, color='green', label='HP 储热')
    ax.fill_between(hours, 0, result['g_eb_ht'], alpha=0.4, color='red', label='EB 储热')
    ax.fill_between(hours, 0, -np.array(result['g_ht_out']), alpha=0.3, color='orange', label='Tank Out')
    ax2 = ax.twinx()
    ax2.plot(hours, result['t_ht'], 'k-o', ms=4, lw=2, label='t_ht')
    ax2.set_ylabel('Temp (C)')
    ax.set_ylabel('kW'); ax.set_title('Heat to STORAGE & Tank Temp')
    ax.legend(fontsize=7); ax.grid(True, alpha=0.3)

    # Panel 5: Cooling
    ax = axes[2, 0]
    ax.bar(hours, result['q_hp'], alpha=0.6, color='cyan', label='HP cold')
    ax.plot(hours, profiles['q_load'], 'k--', lw=2, label='Cooling Load')
    ax2 = ax.twinx()
    ax2.plot(hours, result['t_ct'], 'b-s', ms=4, label='t_ct')
    ax2.set_ylabel('Temp (C)')
    ax.set_ylabel('kW'); ax.set_title('Cooling & Cold Tank')
    ax.legend(fontsize=7); ax.grid(True, alpha=0.3)

    # Panel 6: H2
    ax = axes[2, 1]
    ax.plot(hours, result['h_sto'], 'k-o', ms=5, lw=2, label='H2 Storage')
    ax.axhline(y=config['device']['hst']['sto_max'], color='k', ls=':', label='HST max')
    ax.bar(hours - 0.2, result['h_el'], 0.25, alpha=0.6, color='cyan', label='H2 from EL')
    ax.bar(hours + 0.2, result['h_fc'], 0.25, alpha=0.6, color='blue', label='H2 to FC')
    ax.set_ylabel('kg'); ax.set_title('Hydrogen')
    ax.legend(fontsize=7); ax.grid(True, alpha=0.3)

    plt.tight_layout()
    save_path = os.path.join("Output", "upper_milp_results.png")
    os.makedirs("Output", exist_ok=True)
    plt.savefig(save_path, dpi=150)
    print(f"\n>>> Chart saved: {save_path}")
    plt.close()


def verify(result, profiles):
    c = 4200 / 3.6 / 1000000
    T = 24
    violations = 0
    t_ht_prev = [55.0] + result['t_ht'][:-1]

    for t in range(T):
        if result['z_fc_ht'][t] + result['z_fc_de'][t] > 1:
            print(f"  t={t}: FC mode violation"); violations += 1
        if result['z_hp_ht'][t] + result['z_hp_de'][t] > 1:
            print(f"  t={t}: HP heat routing violation"); violations += 1
        if result['z_eb_ht'][t] + result['z_eb_de'][t] > 1:
            print(f"  t={t}: EB mode violation"); violations += 1

        # Split checks (HP: routed heat <= total, allows waste in cool-only)
        for name, ht, de, tot, is_hp in [
            ('g_fc', result['g_fc_ht'][t], result['g_fc_de'][t], result['g_fc'][t], False),
            ('g_hp', result['g_hp_ht'][t], result['g_hp_de'][t], result['g_hp'][t], True),
            ('g_eb', result['g_eb_ht'][t], result['g_eb_de'][t], result['g_eb'][t], False),
        ]:
            if is_hp:
                if ht + de > tot + 0.1:
                    print(f"  t={t}: {name} split overflow"); violations += 1
            else:
                if abs(ht + de - tot) > 0.1:
                    print(f"  t={t}: {name} split error"); violations += 1

        # Tank balance
        lhs = c * 100000 * (result['t_ht'][t] - t_ht_prev[t])
        rhs = (result['g_fc_ht'][t] + result['g_hp_ht'][t]
               + result['g_eb_ht'][t] - result['g_ht_out'][t])
        if abs(lhs - rhs) > 1.0:
            print(f"  t={t}: tank balance err={abs(lhs-rhs):.1f}"); violations += 1

        # Direct balance
        d = (result['g_fc_de'][t] + result['g_hp_de'][t]
             + result['g_eb_de'][t] + result['g_ht_out'][t])
        if abs(profiles['g_load'][t] - d) > 1.0:
            print(f"  t={t}: direct balance err"); violations += 1

        # Big-M
        for name, z, g in [
            ('FC_ht', result['z_fc_ht'][t], result['g_fc_ht'][t]),
            ('FC_de', result['z_fc_de'][t], result['g_fc_de'][t]),
            ('HP_ht', result['z_hp_ht'][t], result['g_hp_ht'][t]),
            ('HP_de', result['z_hp_de'][t], result['g_hp_de'][t]),
            ('HP_c',  result['z_hp_c'][t],  result['q_hp'][t]),
            ('EB_ht', result['z_eb_ht'][t], result['g_eb_ht'][t]),
            ('EB_de', result['z_eb_de'][t], result['g_eb_de'][t]),
        ]:
            if z == 0 and g > 0.1:
                print(f"  t={t}: {name} Big-M violation"); violations += 1

    if violations == 0:
        print("  All OK!")
    else:
        print(f"  Total violations: {violations}")


def main():
    config_path = "Config/config.json"
    with open(config_path, "rb") as f:
        config = json.load(f)

    profiles = generate_profiles()
    print("=== 24h Load ===")
    print(f"Elec: {min(profiles['p_load']):.0f}-{max(profiles['p_load']):.0f} kW")
    print(f"Therm: {min(profiles['g_load']):.0f}-{max(profiles['g_load']):.0f} kW_th")
    print(f"Cool: {min(profiles['q_load']):.0f}-{max(profiles['q_load']):.0f} kW_cold")

    init = {'t_ht': 55.0, 't_ct': 7.0, 'h_sto': 40.0}
    print(f"Init: t_ht={init['t_ht']}C  t_ct={init['t_ct']}C  h_sto={init['h_sto']}kg")

    print("\n" + "=" * 60)
    print("SOLVING UPPER MILP (binary mode routing)...")
    print("=" * 60)

    milp = UpperMILP(config_path)
    result = milp.solve(profiles, init, verbose=True)

    if result is None:
        print("FAILED")
        return

    print_schedule(result)
    plot_results(result, profiles, config)
    print("\n=== Verification ===")
    verify(result, profiles)
    print("\nDone.")


if __name__ == "__main__":
    main()
