"""PrettyFigure 公共数据图样式模块：色彩克制、简洁清晰的现代顶会论文风。

适用场景：NeurIPS / ICLR / OSDI / SOSP 论文图、本科教材代码图、技术报告实验图。
核心风格：
- 只留左轴与底轴（#666666, 0.8 pt）、向外短刻度（3.5 pt）、极淡浅灰实线网格（#EBEBEB）；
- Okabe-Ito 顶会三色（蓝 #0072B2 / 橙 #D55E00 / 绿 #009E73）及同色系蓝阶；
- 柱状图纯色无黑描边、禁用 hatch 斑马纹；标记点配精细白色描边；
- 数学变量采用 STIX 斜体，图例顶部居中无框横排。
"""
from pathlib import Path
from typing import Optional

import matplotlib

matplotlib.use('Agg')
from matplotlib import font_manager as fm  # noqa: E402
from matplotlib import pyplot as plt  # noqa: E402

DEFAULT_WIDTH_MM = 146.5
DPI = 300

FS_TITLE = 9.5
FS_LABEL = 8.8
FS_TICK = 8.5
FS_NOTE = 8.2

# Okabe-Ito 顶会克制色板 + 同色系蓝阶
NAVY = '#0B3C73'        # 深海蓝
BLUE = '#0072B2'        # 顶会主蓝
MID_BLUE = '#3B8BEB'    # 明朗中蓝
LIGHT_BLUE = '#8FBCE6'  # 柔和浅蓝
TEAL = '#009E73'        # 顶会祖母绿
GREEN = '#009E73'       # 别名
ORANGE = '#D55E00'      # 顶会琥珀橙
RED = '#D55E00'         # 别名（保持克制，不用刺眼大红）
SLATE = '#555555'       # 柔和深灰注释
GRAY = '#888888'        # 基准虚线灰
INK = '#1A1A1A'         # 正文深炭黑
AXIS_GRAY = '#666666'   # 细腻中灰坐标轴
GRID = '#EBEBEB'        # 极淡实线浅灰网格
SOFT_BG = '#F4F3EF'     # 极淡暖灰阴影区


def _resolve_cjk_font(font_path: Optional[str] = None) -> str:
    """优先加载显式指定的字体文件，否则自动探测本机常见简体无衬线字体。"""
    if font_path:
        p = Path(font_path)
        if not p.is_file():
            raise FileNotFoundError(f'指定字体文件不存在：{p}')
        fm.fontManager.addfont(str(p))
        return fm.FontProperties(fname=str(p)).get_name()

    preferred = [
        'Noto Sans CJK SC',
        'Noto Sans SC',
        'Source Han Sans SC',
        'PingFang SC',
        'Hiragino Sans GB',
        'Microsoft YaHei',
        'SimHei',
        'DejaVu Sans',
    ]
    installed = {f.name for f in fm.fontManager.ttflist}
    for name in preferred:
        if name in installed:
            return name
    return 'sans-serif'


def setup(font_path: Optional[str] = None):
    font_name = _resolve_cjk_font(font_path)
    plt.rcParams.update({
        'font.family': font_name,
        'mathtext.fontset': 'stix',
        'font.size': FS_TICK,
        'axes.titlesize': FS_TITLE,
        'axes.titlelocation': 'center',
        'axes.titlepad': 7,
        'axes.titlecolor': INK,
        'axes.labelsize': FS_LABEL,
        'axes.labelcolor': INK,
        'axes.edgecolor': AXIS_GRAY,
        'axes.linewidth': 0.8,
        'axes.spines.top': False,
        'axes.spines.right': False,
        'axes.unicode_minus': False,
        'xtick.direction': 'out',
        'ytick.direction': 'out',
        'xtick.labelsize': FS_TICK,
        'ytick.labelsize': FS_TICK,
        'xtick.color': INK,
        'ytick.color': INK,
        'xtick.major.width': 0.75,
        'ytick.major.width': 0.75,
        'xtick.major.size': 3.5,
        'ytick.major.size': 3.5,
        'xtick.major.pad': 4,
        'ytick.major.pad': 4,
        'legend.fontsize': FS_NOTE,
        'legend.frameon': False,
        'text.color': INK,
        'figure.dpi': DPI,
        'savefig.dpi': DPI,
    })


def style_axes(ax, y_grid: bool = True, x_grid: bool = False):
    """只留左+底细腻中灰轴，极淡浅灰实线网格，完全无冗余装饰。"""
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.spines['left'].set_color(AXIS_GRAY)
    ax.spines['bottom'].set_color(AXIS_GRAY)
    ax.spines['left'].set_linewidth(0.8)
    ax.spines['bottom'].set_linewidth(0.8)
    if y_grid:
        ax.grid(axis='y', color=GRID, linewidth=0.65, linestyle='-', zorder=0)
    if x_grid:
        ax.grid(axis='x', color=GRID, linewidth=0.65, linestyle='-', zorder=0)
    ax.set_axisbelow(True)


def figure(height_mm: float, width_mm: float = DEFAULT_WIDTH_MM, font_path: Optional[str] = None, **kwargs):
    setup(font_path=font_path)
    return plt.figure(figsize=(width_mm / 25.4, height_mm / 25.4), facecolor='white', **kwargs)


def save(fig, out, dpi: int = DPI):
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=dpi, facecolor='white')
    plt.close(fig)
    return out
