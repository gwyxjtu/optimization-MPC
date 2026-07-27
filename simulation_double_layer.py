'''
Author: Antigravity AI
Date: 2026-07-02
Description: Simulation script for the double-layer rolling MPC/eMPC framework.
             Simulates microgrid operations over 24 hours in 5-minute steps
             (aligned with the deployed control period).
             Compares base case (no tracking correction) with eMPC closed-loop tracking.
'''

import os
import json
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from Model.optimization_day import OptimizationDay
from Model.control_empc import ExplicitController, EMPCFallbackPlanner

def simulate():
    # 1. 加载参数与日前数据
    config_path = "Config/config.json"
    input_24h_path = "Input/input_24h.xls"
    input_now_path = "Input/input_now.xls"
    
    with open(config_path, "rb") as f:
        config = json.load(f)
        
    load_data = pd.read_excel(input_24h_path)
    sto_0h = pd.read_excel(input_now_path)
    
    # 物理与系统参数
    c = 4200 / 3.6 / 1000000
    m_ht = config['device']['ht']['water_max']
    m_ct = config['device']['ct']['water_max']
    k_fc_p = config['device']['fc']['eta_fc_p']
    k_fc_g = config['device']['fc']['eta_fc_g']
    k_hp_g = config['device']['hp']['beta_hpg']
    k_hp_q = config['device']['hp']['beta_hpq']
    k_eb = config['device']['eb']['beta_eb']
    k_el = config['device']['el']['beta_el']
    k_pv = config['device']['pv']['beta_pv']
    a_pv = 500  # 光伏面积

    # 日内控制周期: 5 min (与实际部署一致)
    dt = 5.0 / 60.0
    steps_per_hour = 12
    
    # 首先计算全局 24h 日前规划作为全局基准轨迹
    sto_end = sto_0h.copy()
    sto_end['time'] = 24
    sto_end['end_slack'] = True
    sto_end.index = [24]
    
    print(">>> 正在生成全局 24h 日前参考计划...")
    dict_control, dict_plot_ref = OptimizationDay(
        parameter_json=config, 
        load_json=load_data, 
        begin_time=0, 
        time_scale=24, 
        storage_begin_json=sto_0h, 
        storage_end_json=sto_end
    )
    
    # 2. 模拟 5 分钟高频波动环境，仿真步数 = 24h * 12 = 288 步
    np.random.seed(42)  # 保证结果可复现
    n_steps = 24 * steps_per_hour
    
    # 生成 5 分钟的负荷与光伏出力（含高频随机波动）
    p_load_ref = np.repeat(list(load_data['ele_load']), steps_per_hour)
    g_load_ref = np.repeat(list(load_data['g_load']), steps_per_hour)
    q_load_ref = np.repeat(list(load_data['q_load']), steps_per_hour)
    solar_ref = np.repeat(list(load_data['solar']), steps_per_hour)
    
    # 实际波动值
    p_load_real = np.clip(p_load_ref + np.random.normal(0, 8.0, n_steps), 0, None)
    g_load_real = np.clip(g_load_ref + np.random.normal(0, 15.0, n_steps), 0, None)
    q_load_real = np.clip(q_load_ref + np.random.normal(0, 10.0, n_steps), 0, None)
    solar_real = np.clip(solar_ref + np.random.normal(0, 0.05, n_steps), 0, None)
    
    # 提取日前参考轨迹的状态和控制律以进行 5 分钟重复
    t_ht_ref = np.repeat(dict_plot_ref['t_ht'], steps_per_hour)
    t_ct_ref = np.repeat(dict_plot_ref['t_ct'], steps_per_hour)
    h_sto_ref = np.repeat(dict_plot_ref['h_hst'], steps_per_hour)
    
    p_fc_ref = np.repeat(dict_plot_ref['p_fc'], steps_per_hour)
    p_hp_ref = np.repeat(dict_plot_ref['p_hp'], steps_per_hour)
    p_eb_ref = np.repeat(dict_plot_ref['p_eb'], steps_per_hour)
    p_el_ref = np.repeat(dict_plot_ref['p_el'], steps_per_hour)
    
    # 购电参考量 (利用日前平衡方程反算)
    p_pump_ref = 3.5
    p_pv_ref = solar_ref * a_pv * k_pv
    p_pur_ref = np.clip(
        p_el_ref + p_eb_ref + p_hp_ref + p_pump_ref + p_load_ref - p_fc_ref - p_pv_ref,
        0, None)
    
    # 初始化控制器
    empc_controller = ExplicitController(config)
    fallback_planner = EMPCFallbackPlanner(config)
    
    # ------------------ 平行仿真 A: 无跟踪纠偏（纯开环执行日前出力） ------------------
    print(">>> 运行开环对比组仿真...")
    t_ht_a = np.zeros(n_steps + 1)
    t_ct_a = np.zeros(n_steps + 1)
    h_sto_a = np.zeros(n_steps + 1)
    
    t_ht_a[0] = sto_0h['t_ht'][0]
    t_ct_a[0] = sto_0h['t_ct'][0]
    h_sto_a[0] = sto_0h['hst_kg'][0]
    
    for t in range(n_steps):
        # 实际设备出力等于日前参考出力
        p_fc = p_fc_ref[t]
        p_hp = p_hp_ref[t]
        p_el = p_el_ref[t]
        p_eb = p_eb_ref[t]
        
        # 热、冷和储能状态演化 (5分钟步长)
        h_fc = p_fc / k_fc_p if k_fc_p > 0 else 0
        h_el = p_el * k_el
        
        # 实际产热/产冷量
        g_fc = k_fc_g * h_fc
        g_hp = k_hp_g * p_hp
        g_eb = k_eb * p_eb
        q_hp = k_hp_q * p_hp
        
        # 物理温度状态转移
        t_ht_a[t+1] = t_ht_a[t] + dt / (c * m_ht) * (g_fc + g_hp + g_eb - g_load_real[t])
        t_ct_a[t+1] = t_ct_a[t] + dt / (c * m_ct) * (q_load_real[t] - q_hp)
        h_sto_a[t+1] = h_sto_a[t] + dt * (h_el - h_fc)
        
    # ------------------ 平行仿真 B: 包含 eMPC 跟踪纠偏 ------------------
    print(">>> 运行 eMPC 闭环跟踪组仿真...")
    t_ht_b = np.zeros(n_steps + 1)
    t_ct_b = np.zeros(n_steps + 1)
    h_sto_b = np.zeros(n_steps + 1)
    
    # 记录实际运行时的控制出力
    p_fc_b = np.zeros(n_steps)
    p_hp_b = np.zeros(n_steps)
    p_el_b = np.zeros(n_steps)
    p_eb_b = np.zeros(n_steps)
    p_pur_b = np.zeros(n_steps)
    
    t_ht_b[0] = sto_0h['t_ht'][0]
    t_ct_b[0] = sto_0h['t_ct'][0]
    h_sto_b[0] = sto_0h['hst_kg'][0]
    
    for t in range(n_steps):
        # 准备当前状态、日前参考和环境输入
        x_meas = [t_ht_b[t], t_ct_b[t], h_sto_b[t]]
        x_ref = [t_ht_ref[t], t_ct_ref[t], h_sto_ref[t]]
        u_ref = [p_fc_ref[t], p_hp_ref[t], p_el_ref[t], p_eb_ref[t], p_pur_ref[t]]
        d_meas = [p_load_real[t], g_load_real[t], q_load_real[t], solar_real[t]]
        d_ref = [p_load_ref[t], g_load_ref[t], q_load_ref[t], solar_ref[t]]
        
        # 调用 eMPC 控制器进行极速查表控制计算
        u_act = empc_controller.solve(x_meas, x_ref, u_ref, d_meas, d_ref)
        p_fc, p_hp, p_el, p_eb, p_pur = u_act
        
        # 记录控制动作
        p_fc_b[t] = p_fc
        p_hp_b[t] = p_hp
        p_el_b[t] = p_el
        p_eb_b[t] = p_eb
        p_pur_b[t] = p_pur
        
        # 实际系统的物理演化
        h_fc = p_fc / k_fc_p if k_fc_p > 0 else 0
        h_el = p_el * k_el
        g_fc = k_fc_g * h_fc
        g_hp = k_hp_g * p_hp
        g_eb = k_eb * p_eb
        q_hp = k_hp_q * p_hp
        
        t_ht_b[t+1] = t_ht_b[t] + dt / (c * m_ht) * (g_fc + g_hp + g_eb - g_load_real[t])
        t_ct_b[t+1] = t_ct_b[t] + dt / (c * m_ct) * (q_load_real[t] - q_hp)
        h_sto_b[t+1] = h_sto_b[t] + dt * (h_el - h_fc)
        
    # ------------------ 3. 统计经济指标与绘图 ------------------
    # 分时电价 5 分钟级展开
    lambda_ele = np.repeat(list(config['price']['ele_TOU_price']), steps_per_hour)
    h_price = config['price']['hydrogen_price']
    
    # 累计购电与购氢开销 (功率×时间步长 → 电量)
    cost_a_ele = np.sum(p_pur_ref * dt * lambda_ele)
    cost_a_h2 = 0.0 # 假设日内无额外购氢
    cost_b_ele = np.sum(p_pur_b * dt * lambda_ele)
    
    print("\n================== 仿真结果统计 ==================")
    print(f"控制周期: {dt*60:.0f} min | 日步数: {n_steps}")
    print(f"基准日前调度电费开销: {cost_a_ele:.2f} 元")
    print(f"闭环 eMPC 控制电费开销: {cost_b_ele:.2f} 元 (在消除高频波动的状况下)")
    
    # 绘制对比曲线
    plt.rcParams['font.sans-serif'] = ['Heiti TC', 'PingFang HK', 'Arial Unicode MS', 'SimHei', 'sans-serif']
    plt.rcParams['axes.unicode_minus'] = False
    fig, axs = plt.subplots(3, 1, figsize=(10, 12), sharex=True)
    time_axis = np.arange(n_steps + 1) * dt
    
    # 子图1：热水罐温度
    axs[0].plot(time_axis, [t_ht_ref[0]] + list(t_ht_ref), 'k--', label="日前参考温度 (Ref)")
    axs[0].plot(time_axis, t_ht_a, 'r-', alpha=0.7, label="无纠偏实际温度 (Open-loop)")
    axs[0].plot(time_axis, t_ht_b, 'g-', label="eMPC 闭环实际温度 (eMPC)")
    axs[0].axhline(y=config['device']['ht']['t_max'], color='gray', linestyle=':', label='温度上限')
    axs[0].axhline(y=config['device']['ht']['t_min'], color='gray', linestyle=':', label='温度下限')
    axs[0].set_ylabel("热水罐温度 (°C)")
    axs[0].legend(loc="upper right")
    axs[0].grid(True)
    axs[0].set_title("日前-日内双层 eMPC 闭环控制仿真结果对比 (5 min)")
    
    # 子图2：冷水罐温度
    axs[1].plot(time_axis, [t_ct_ref[0]] + list(t_ct_ref), 'k--', label="日前参考温度 (Ref)")
    axs[1].plot(time_axis, t_ct_a, 'r-', alpha=0.7, label="无纠偏实际温度 (Open-loop)")
    axs[1].plot(time_axis, t_ct_b, 'g-', label="eMPC 闭环实际温度 (eMPC)")
    axs[1].axhline(y=config['device']['ct']['t_max'], color='gray', linestyle=':', label='温度上限')
    axs[1].axhline(y=config['device']['ct']['t_min'], color='gray', linestyle=':', label='温度下限')
    axs[1].set_ylabel("冷水罐温度 (°C)")
    axs[1].legend(loc="upper right")
    axs[1].grid(True)
    
    # 子图3：储氢压力/氢气储量
    axs[2].plot(time_axis, [h_sto_ref[0]] + list(h_sto_ref), 'k--', label="日前参考氢量 (Ref)")
    axs[2].plot(time_axis, h_sto_a, 'r-', alpha=0.7, label="无纠偏实际氢量 (Open-loop)")
    axs[2].plot(time_axis, h_sto_b, 'g-', label="eMPC 闭环实际氢量 (eMPC)")
    axs[2].set_ylabel("储氢量 (kg)")
    axs[2].set_xlabel("时间 (Hours)")
    axs[2].legend(loc="upper right")
    axs[2].grid(True)
    
    plt.tight_layout()
    
    # 保存绘图结果到 Output 目录
    artifacts_dir = "Output"
    os.makedirs(artifacts_dir, exist_ok=True)
    fig_save_path = os.path.join(artifacts_dir, "simulation_results.png")
    plt.savefig(fig_save_path, dpi=300)
    print(f">>> 结果对比图已成功生成并保存至: {fig_save_path}")
    plt.close()

if __name__ == '__main__':
    simulate()
