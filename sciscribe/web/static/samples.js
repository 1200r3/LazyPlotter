// Built-in example documents for sciscribe Studio (Markdown + LaTeX + mhchem + \struct).
// String.raw keeps every TeX backslash as written; FENCE avoids a literal backtick run inside a template.
const FENCE = '```';

export const SAMPLES = [
  {
    id: 'young-modulus',
    title: '大学物理：拉伸法测杨氏模量（公式 + 表格 + 拟合图）',
    markdown: String.raw`# 实验一：拉伸法测金属丝的杨氏模量

## 一、实验原理

设金属丝原长为 $L$、直径为 $d$，挂上质量为 $m$ 的砝码后伸长 $\Delta L$，由胡克定律可得：

$$E = \frac{4mgL}{\pi d^2 \Delta L}$$

## 二、实验数据

| 次数 $i$ | 砝码质量 $m$ (kg) | 标尺读数 $x$ (mm) |
|:--:|:--:|--:|
| 1 | 0.500 | 1.27 |
| 2 | 1.000 | 2.54 |
| 3 | 1.500 | 3.81 |
| 4 | 2.000 | 5.08 |

## 三、作图与线性拟合

${FENCE}plot
title: 砝码质量与标尺读数的关系
x: m / kg
y: x / mm
data: 0.5, 1.27; 1.0, 2.54; 1.5, 3.81; 2.0, 5.08
${FENCE}

合成不确定度：$u_C = \sqrt{u_A^2 + u_B^2}$。
`,
  },
  {
    id: 'titration',
    title: '分析化学：高锰酸钾法配平与弱酸电离（mhchem）',
    markdown: String.raw`# 实验三：高锰酸钾法测定过氧化氢

## 一、标定与测定反应

高锰酸钾标准溶液在酸性条件下用草酸钠标定：

$$\ce{2MnO4- + 5C2O4^{2-} + 16H+ ->[\Delta] 2Mn^{2+} + 10CO2 ^ + 8H2O}$$

再用标定好的溶液滴定过氧化氢：

$$\ce{2KMnO4 + 5H2O2 + 3H2SO4 -> K2SO4 + 2MnSO4 + 5O2 ^ + 8H2O}$$

## 二、弱电解质的电离平衡

乙酸在水溶液中部分电离：

$$\ce{CH3COOH <=> CH3COO- + H+}$$

电离常数 $K_a = \frac{c(\mathrm{H^+})\, c(\mathrm{CH_3COO^-})}{c(\mathrm{CH_3COOH})}$，当 $c / K_a > 500$ 时 $c(\mathrm{H^+}) \approx \sqrt{K_a c}$。
`,
  },
  {
    id: 'aspirin',
    title: '有机化学：阿司匹林的合成（键线式 \\struct）',
    markdown: String.raw`# 有机化学：阿司匹林的合成

水杨酸与乙酸酐在浓硫酸催化下加热，生成乙酰水杨酸（阿司匹林）：

$$\ce{\struct{salicylic_acid} + (CH3CO)2O -> \struct{aspirin} + CH3COOH}$$

酯化反应制备乙酸乙酯：

$$\ce{\struct{acetic_acid} + \struct{ethanol} <=>[H2SO4][\Delta] \struct{ethyl_acetate} + H2O}$$

取代位置：邻位 $\struct{benzene; 1:OH, 2:CH3}$，间位 $\struct{benzene; 1:OH, 3:CH3}$，对位 $\struct{benzene; 1:OH, 4:CH3}$。
`,
  },
];

export const DEFAULT_SAMPLE_ID = 'young-modulus';
