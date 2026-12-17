# 合成原理图预览: stm32f103c8t6_min_system

- 状态: **COMMITTED**
- 图纸: A4 / 多页策略: auto
- 描述: STM32F103C8T6 minimal system: USB-C 5V input, AMS1117-3.3, 8MHz HSE crystal, NRST RC + button, BOOT0 pulldown, power LED, SWD + UART headers
- 电源轨: 3V3=3.3V, VBUS=5V
- 器件数: 25 | 预期连接数: 82 | 悬空声明: 36

## 功能块

| block_id | 页面 | 类型 | 图框主标题 (中文) | 副标题 | 主器件 |
| --- | --- | --- | --- | --- | --- |
| `usbc_in` | USB-C供电、3.3V稳压 | usbc_power_in | USB Type-C 供电输入 | [01] USB Type-C 5V Power Input | C2765186 |
| `ldo_3v3` | USB-C供电、3.3V稳压 | ldo_regulator | LDO 线性稳压 | [02] AMS1117-3.3 5V -> 3.3V LDO | C6186 |
| `mcu_core` | STM32F103主控最小系统 | mcu_core | MCU 主控核心 | [03] STM32F103C8T6 MCU + 8MHz HSE | C8734 |
| `reset_btn` | USB-C供电、3.3V稳压 | button_bank | 按键模块 | [04] Reset Button (NRST -> GND) | (自动选型) |
| `swd_header` | USB-C供电、3.3V稳压 | header_io | 排针接口 | [05] SWD Header | (自动选型) |
| `uart_header` | UART串口接口 | header_io | 排针接口 | [06] UART Header | (自动选型) |

## 器件清单

| 位号 | 类别 | 值 | MPN | LCSC | 页面 | 坐标 |
| --- | --- | --- | --- | --- | --- | --- |
| `C1` | capacitor | 10uF | CL10A106KP8NNNC | C19702 | USB-C供电、3.3V稳压 | (510, 620) |
| `C10` | capacitor | 100nF | CC0603KRX7R9BB104 | C14663 | STM32F103主控最小系统 | (940, 640) |
| `C11` | capacitor | 100nF | CC0603KRX7R9BB104 | C14663 | STM32F103主控最小系统 | (1010, 640) |
| `C2` | capacitor | 10uF | CL10A106KP8NNNC | C19702 | USB-C供电、3.3V稳压 | (630, 630) |
| `C3` | capacitor | 10uF | CL10A106KP8NNNC | C19702 | USB-C供电、3.3V稳压 | (900, 630) |
| `C4` | capacitor | 100nF | CC0603KRX7R9BB104 | C14663 | USB-C供电、3.3V稳压 | (970, 630) |
| `C5` | capacitor | 100nF | CC0603KRX7R9BB104 | C14663 | STM32F103主控最小系统 | (520, 490) |
| `C6` | capacitor | 10uF | CL10A106KP8NNNC | C19702 | STM32F103主控最小系统 | (590, 530) |
| `C7` | capacitor | 100nF | CC0603KRX7R9BB104 | C14663 | STM32F103主控最小系统 | (590, 390) |
| `C8` | capacitor | 22pF | CL10C220JB8NNNC | C1653 | STM32F103主控最小系统 | (700, 510) |
| `C9` | capacitor | 22pF | CL10C220JB8NNNC | C1653 | STM32F103主控最小系统 | (860, 510) |
| `D1` | led | KT-0603R | KT-0603R | C2286 | STM32F103主控最小系统 | (980, 380) |
| `J1` | connector | TYPE-C 16PIN 2MD(073) | TYPE-C 16PIN 2MD(073) | C2765186 | USB-C供电、3.3V稳压 | (175, 625) |
| `J2` | connector | B-2100S04P-A110 | B-2100S04P-A110 | C124378 | USB-C供电、3.3V稳压 | (710, 365) |
| `J3` | connector | B-2100S04P-A110 | B-2100S04P-A110 | C124378 | UART串口接口 | (190, 645) |
| `R1` | resistor | 5.1kΩ | 0603WAF5101T5E | C23186 | USB-C供电、3.3V稳压 | (340, 620) |
| `R2` | resistor | 5.1kΩ | 0603WAF5101T5E | C23186 | USB-C供电、3.3V稳压 | (440, 620) |
| `R3` | resistor | 10kΩ | 0603WAF1002T5E | C25804 | STM32F103主控最小系统 | (520, 570) |
| `R4` | resistor | 10kΩ | 0603WAF1002T5E | C25804 | STM32F103主控最小系统 | (520, 370) |
| `R5` | resistor | 10kΩ | 0603WAF1002T5E | C25804 | STM32F103主控最小系统 | (700, 380) |
| `R6` | resistor | 650Ω | 0603WAF6500T5E | C407513 | STM32F103主控最小系统 | (830, 380) |
| `SW1` | switch | TS-1187A-B-A-B | TS-1187A-B-A-B | C318884 | USB-C供电、3.3V稳压 | (200, 310) |
| `U1` | ic | AMS1117-3.3 | AMS1117-3.3 | C6186 | USB-C供电、3.3V稳压 | (765, 630) |
| `U2` | ic | STM32F103C8T6 | STM32F103C8T6 | C8734 | STM32F103主控最小系统 | (245, 545) |
| `Y1` | crystal | 8Mhz/20PF/10PPM/40R内阻/无源晶振3225 | 8Mhz/20PF/10PPM/40R内阻/无源晶振3225 | C9900023313 | STM32F103主控最小系统 | (780, 620) |

## 网络连接 (Intended Netlist)

- **3V3**: C10.2(2), C11.2(2), C3.2(2), C4.2(2), C6.2(2), C7.2(2), J2.1(1), J3.1(1), R3.2(2), R6.1(1), U1.2(VOUT), U1.4(VOUT), U2.1(VBAT), U2.24(VDD_1), U2.36(VDD_2), U2.48(VDD_3), U2.9(VDDA)
- **BOOT0**: R4.2(2), U2.44(BOOT0)
- **BOOT1**: R5.2(2), U2.20(PB2)
- **GND**: C1.1(1), C10.1(1), C11.1(1), C2.1(1), C3.1(1), C4.1(1), C5.1(1), C6.1(1), C7.1(1), C8.1(1), C9.1(1), D1.2(K), J1.13(EH), J1.14(EH), J1.A1B12(GND), J1.B1A12(GND), J2.4(4), J3.4(4), R1.1(1), R2.1(1), R4.1(1), R5.1(1), SW1.3(C), SW1.4(D), U1.1(GND), U2.23(VSS_1), U2.35(VSS_2), U2.47(VSS_3), U2.8(VSSA), Y1.2(GND), Y1.4(GND)
- **MCU_CORE_LED_A**: D1.1(A), R6.2(2)
- **NRST**: C5.2(2), R3.1(1), SW1.1(A), SW1.2(B), U2.7(NRST)
- **OSC_IN**: C8.2(2), U2.5(PD0-OSC_IN), Y1.1(OSC1)
- **OSC_OUT**: C9.2(2), U2.6(PD1-OSC_OUT), Y1.3(OSC2)
- **SWCLK**: J2.3(3), U2.37(PA14)
- **SWDIO**: J2.2(2), U2.34(PA13)
- **UART_RX**: J3.3(3), U2.31(PA10)
- **UART_TX**: J3.2(2), U2.30(PA9)
- **USB_CC1**: J1.A5(CC1), R1.2(2)
- **USB_CC2**: J1.B5(CC2), R2.2(2)
- **VBUS**: C1.2(2), C2.2(2), J1.A4B9(VBUS), J1.B4A9(VBUS), U1.3(VIN)

## 有意悬空引脚 (No-Connect)

- J1.B8(SBU2), J1.B7(Dn2), J1.A6(Dp1), J1.A7(Dn1), J1.B6(Dp2), J1.A8(SBU1), U2.2(PC13-TAMPER-RTC), U2.3(PC14-OSC32_IN), U2.4(PC15-OSC32_OUT), U2.10(PA0-WKUP), U2.11(PA1), U2.12(PA2), U2.13(PA3), U2.14(PA4), U2.15(PA5), U2.16(PA6), U2.17(PA7), U2.18(PB0), U2.19(PB1), U2.21(PB10), U2.22(PB11), U2.25(PB12), U2.26(PB13), U2.27(PB14), U2.28(PB15), U2.29(PA8), U2.32(PA11), U2.33(PA12), U2.38(PA15), U2.39(PB3), U2.40(PB4), U2.41(PB5), U2.42(PB6), U2.43(PB7), U2.45(PB8), U2.46(PB9)

## 直接连线比例: 2.4% (2/82 引脚)

## 质量闸门

| Gate | 名称 | 结果 | 说明 |
| --- | --- | --- | --- |
| G1_DRC_GRID | 增量 DRC 零错误 + 零离格 | PASS | DRC ERROR: 0 -> 0（新增 0 项）；NETOBJECTONGRID: 0 -> 0（新增 0 项） |
| G2_OVERLAP | 多页器件零重叠校验 + 页面边界/模块图框/网络标签可读性 | PASS | 组件重叠数: 0 -> 0；布局/图框校验: OK；网络标签遮挡: 8 处 |
| G3_TOPOLOGY | 目标拓扑与实读网表 100% 同构校验（全引脚） | PASS | 全部 25 颗器件、118 个物理引脚与实读 JLCEDA 网表 100% 同构（全引脚审计：0 虚连、0 短接、0 意外连接）。；直接连线比例=2.4% |
| G4_FORMAT | 磁盘 .esch2 官方格式静态校验 | PASS | STM32F103主控最小系统.esch2: OK (2095 records); UART串口接口.esch2: OK (400 records); USB-C供电、3.3V稳压.esch2: OK (1748 records) |
| G5_SCHGUARD_AUDIT | SchGuard R1–R6 硬件设计规范闭环体检 | PASS | Critical/Error=0, Total Findings=2, Auto-ECO=YES |

## 合成备注

- 已按页面内容自动命名图页: USB-C供电、3.3V稳压 / STM32F103主控最小系统 / UART串口接口
- AMS1117-3.3 使用离线经验证器件参数卡补齐: vin_min_v=4.75（未访问网络，来源: 内置离线规格卡）
- Gate 5 自检发现 1 项可自动收敛项，触发闭环 ECO 自愈。
- 已统一显示 25 颗合成器件的具体值/型号标签
- 网络标签遮挡警告 8 处（不影响电气连通性）
- STM32F103主控最小系统: 网络标签 OSC_OUT @(830,630) 落在器件 bbox (725.0, 585.0, 835.0, 655.0) 内
- STM32F103主控最小系统: 网络标签 UART_TX @(340,480) 落在器件 bbox (145.0, 405.0, 345.0, 685.0) 内
- STM32F103主控最小系统: 网络标签 UART_RX @(340,490) 落在器件 bbox (145.0, 405.0, 345.0, 685.0) 内
- STM32F103主控最小系统: 网络标签 SWCLK @(340,550) 落在器件 bbox (145.0, 405.0, 345.0, 685.0) 内
- STM32F103主控最小系统: 网络标签 BOOT0 @(340,620) 落在器件 bbox (145.0, 405.0, 345.0, 685.0) 内
- 已补齐 EasyEDA API 文本记录的 strikeout 字段: STM32F103主控最小系统.esch2, UART串口接口.esch2, USB-C供电、3.3V稳压.esch2
