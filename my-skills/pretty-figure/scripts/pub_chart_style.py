"""PrettyFigure 公共数据图样式模块：色彩克制、简洁清晰的现代顶会论文风。

适用场景：Nature MI / NeurIPS / ICML / ICLR / ECCV / OSDI 论文图、本科教材代码图、技术报告实验图。
核心风格：
- 只留左轴与底轴（#666666, 0.8 pt）、向外短刻度（3.5 pt），支持极简无网格或极淡浅灰实线网格（#EBEBEB）；
- 双色板策略：
  1) 2–3 组均势对比：Okabe-Ito 顶会三色（蓝 #0072B2 / 橙 #D55E00 / 绿 #009E73）；
  2) 多方法对比（5–10 个 baseline）：主角深蓝高亮（#0F4D92 / #3775BA）+ 对手低饱和柔化退后；
- 常规柱状图纯色无黑描边、禁用老式 hatch；标记点配精细白色描边；
- 数学变量采用 STIX 斜体；矢量导出强制保留可编辑文字（pdf.fonttype=42, svg.fonttype='none'）。
"""
from pathlib import Path
from typing import Iterable, Optional, Sequence, Union

import matplotlib
import numpy as np

matplotlib.use('Agg')
from matplotlib import font_manager as fm  # noqa: E402
from matplotlib import pyplot as plt  # noqa: E402

DEFAULT_WIDTH_MM = 146.5
DPI = 300

FS_TITLE = 9.5
FS_LABEL = 8.8
FS_TICK = 8.5
FS_NOTE = 8.2

# 1. Okabe-Ito 顶会克制色板 + 同色系蓝阶（适用于 2–3 组均势对比）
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

# 2. 主角深蓝高亮 + 低饱和柔化退后色板（蒸馏自 figures4papers，适用于多 baseline 对比）
HERO_BLUE = '#0F4D92'       # Ours 主角深蓝
HERO_BLUE_2 = '#3775BA'     # Ours 辅助中蓝 / 消融基色
MUTED_GRAY = '#CFCECE'      # 退后中性灰
MUTED_SAND = '#F2E5A8'      # 退后淡暖黄
MUTED_RED_1 = '#F6CFCB'     # 退后极淡粉
MUTED_RED_2 = '#E9A6A1'     # 退后柔珊瑚粉
MUTED_RED_3 = '#C77A78'     # 退后低饱和砖红
MUTED_PURPLE = '#D4B8D4'    # 退后淡紫灰
MUTED_TAN = '#D9A77A'       # 退后柔沙棕
MUTED_GREEN_1 = '#DDF3DE'   # 退后极淡绿
MUTED_GREEN_2 = '#AADCA9'   # 退后柔浅绿
MUTED_GREEN_3 = '#8BCF8B'   # 退后低饱和中绿

MUTED_BASELINES = (
    MUTED_GRAY,
    MUTED_SAND,
    MUTED_RED_1,
    MUTED_PURPLE,
    MUTED_TAN,
    MUTED_GREEN_1,
    MUTED_GREEN_2,
    MUTED_GREEN_3,
)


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
        'Helvetica',
        'Arial',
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
        # 矢量导出保持文字可编辑、不转曲
        'pdf.fonttype': 42,
        'ps.fonttype': 42,
        'svg.fonttype': 'none',
    })


def style_axes(ax, y_grid: bool = True, x_grid: bool = False):
    """只留左+底细腻中灰轴；按需开启极淡浅灰实线网格（多线/精简图可设 y_grid=False）。"""
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.spines['left'].set_color(AXIS_GRAY)
    ax.spines['bottom'].set_color(AXIS_GRAY)
    ax.spines['left'].set_linewidth(0.8)
    ax.spines['bottom'].set_linewidth(0.8)
    ax.grid(False)
    if y_grid:
        ax.grid(axis='y', color=GRID, linewidth=0.65, linestyle='-', zorder=0)
    if x_grid:
        ax.grid(axis='x', color=GRID, linewidth=0.65, linestyle='-', zorder=0)
    ax.set_axisbelow(True)


def tight_ylim(
    ax,
    values: Iterable[float],
    pad_ratio: float = 0.12,
    lower_bound: Optional[float] = None,
    upper_bound: Optional[float] = None,
):
    """按数据分布动态收紧 Y 轴范围，避免数据挤在窄带内。"""
    arr = np.asarray(list(values), dtype=float)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return
    vmin, vmax = float(arr.min()), float(arr.max())
    span = max(vmax - vmin, 1e-6)
    lo = vmin - span * pad_ratio
    hi = vmax + span * pad_ratio
    if lower_bound is not None:
        lo = max(lo, lower_bound)
    if upper_bound is not None:
        hi = min(hi, upper_bound)
    ax.set_ylim(lo, hi)


def add_legend_panel(
    ax,
    source_ax=None,
    handles=None,
    labels=None,
    loc: str = 'center left',
    ncol: int = 1,
    **kwargs,
):
    """将指定子图设为纯无轴图例面板，避免图例遮挡数据区。"""
    ax.set_axis_off()
    if handles is None or labels is None:
        if source_ax is None:
            raise ValueError('必须提供 source_ax 或同时提供 handles 与 labels')
        handles, labels = source_ax.get_legend_handles_labels()
    return ax.legend(handles, labels, loc=loc, ncol=ncol, frameon=False, **kwargs)


def plot_clean_heatmap(
    ax,
    matrix,
    x_labels: Optional[Sequence[str]] = None,
    y_labels: Optional[Sequence[str]] = None,
    cmap: str = 'Reds',
    fmt: str = '{:.0f}',
    cbar_label: Optional[str] = None,
    annotate: bool = True,
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    grid_lw: float = 1.4,
):
    """单色系连续渐变 + 白色网格分隔 + 自动黑白反色标注的克制热力图。"""
    data = np.asarray(matrix, dtype=float)
    im = ax.imshow(data, cmap=cmap, aspect='auto', vmin=vmin, vmax=vmax)

    nrows, ncols = data.shape
    ax.set_xticks(np.arange(ncols))
    ax.set_yticks(np.arange(nrows))
    if x_labels is not None:
        ax.set_xticklabels(x_labels)
    if y_labels is not None:
        ax.set_yticklabels(y_labels)

    # 隐藏外边框并用白色细线分隔每个单元格
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_xticks(np.arange(ncols + 1) - 0.5, minor=True)
    ax.set_yticks(np.arange(nrows + 1) - 0.5, minor=True)
    ax.grid(which='minor', color='white', linestyle='-', linewidth=grid_lw)
    ax.tick_params(which='minor', bottom=False, left=False)

    if annotate:
        lo = float(np.nanmin(data)) if vmin is None else vmin
        hi = float(np.nanmax(data)) if vmax is None else vmax
        threshold = lo + (hi - lo) * 0.55
        for i in range(nrows):
            for j in range(ncols):
                val = data[i, j]
                if not np.isfinite(val):
                    continue
                color = 'white' if val >= threshold else INK
                ax.text(j, i, fmt.format(val), ha='center', va='center', color=color, fontsize=FS_NOTE)

    cbar = ax.figure.colorbar(im, ax=ax, fraction=0.04, pad=0.03)
    cbar.outline.set_visible(False)
    if cbar_label:
        cbar.set_label(cbar_label, fontsize=FS_LABEL, color=INK)
    cbar.ax.tick_params(labelsize=FS_TICK, color=AXIS_GRAY)
    return im, cbar


def figure(height_mm: float, width_mm: float = DEFAULT_WIDTH_MM, font_path: Optional[str] = None, **kwargs):
    setup(font_path=font_path)
    return plt.figure(figsize=(width_mm / 25.4, height_mm / 25.4), facecolor='white', **kwargs)


def save(
    fig,
    out: Union[str, Path],
    dpi: int = DPI,
    formats: Optional[Sequence[str]] = None,
    close: bool = True,
    bbox_inches: Optional[str] = 'tight',
    pad_inches: float = 0.04,
):
    """保存单格式或多格式（如 formats=('png', 'pdf')），保持向后兼容。"""
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    save_kwargs = {'dpi': dpi, 'facecolor': 'white'}
    if bbox_inches is not None:
        save_kwargs['bbox_inches'] = bbox_inches
        save_kwargs['pad_inches'] = pad_inches

    if not formats:
        fig.savefig(out_path, **save_kwargs)
        result = out_path
    else:
        saved = []
        stem = out_path.with_suffix('')
        for ext in formats:
            ext_clean = ext.lstrip('.').lower()
            target = stem.with_suffix(f'.{ext_clean}')
            fig.savefig(target, **save_kwargs)
            saved.append(target)
        result = saved

    if close:
        plt.close(fig)
    return result
