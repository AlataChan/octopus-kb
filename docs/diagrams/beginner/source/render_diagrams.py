"""Beginner layouts using the Lanshu skill's rendering, fonts and validation.

The original skill renderer is imported, never modified. Layout and motion paths
are adapted together so animation follows only the arrows in these diagrams.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path

from PIL import Image, ImageDraw


HERE = Path(__file__).resolve().parent
OUT = HERE.parent
T = {"bg": "#f6f0e4", "ink": "#292724", "muted": "#68645d",
     "green": "#168a50", "green_fill": "#e3f2e8", "amber": "#ac651c",
     "sand": "#f7e9d4", "red": "#ae473c", "red_fill": "#f8e4df",
     "line": "#b9b2a7", "white": "#ffffff"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--renderer", type=Path, default=Path.home() / ".agents/skills/lanshu-animated-architecture-diagram/scripts/render_animated_diagram.py")
    parser.add_argument("--only", choices=["overview", "document-routing"])
    args = parser.parse_args()
    spec_mod = importlib.util.spec_from_file_location("lanshu_renderer", args.renderer)
    r = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(r)
    original_static, original_animate = r.render_static, r.animate_frame
    original_finish = r.premium_finish

    def text(ex, draw, value, x, y, w, h, size=28, color=None, bold=False, align="left"):
        r.draw_text(ex, draw, value, x, y, w, h, size, color or T["ink"], align,
                    bold=bold, spacing=7, fit=False)

    def rect(ex, draw, x, y, w, h, fill=None, stroke=None, style="solid"):
        r.draw_rect(ex, draw, x, y, w, h, stroke or T["line"], fill or T["white"], 2, 18, style)

    def arrow(ex, draw, points, dashed=False):
        r.draw_line(ex, draw, points, T["ink"], 3, "dashed" if dashed else "solid", True)
        ex.elements[-1]["startArrowhead"] = None
        ex.elements[-1]["endArrowhead"] = "arrow"

    def card(ex, draw, title, body, x, y, w, h, color="green", size=31):
        fill = T["green_fill"] if color == "green" else T["sand"] if color == "amber" else T["red_fill"]
        stroke = T[color]
        rect(ex, draw, x, y, w, h, fill, stroke)
        text(ex, draw, title, x+22, y+24, w-44, 54, size, stroke, True)
        text(ex, draw, body, x+22, y+88, w-44, h-102, 25, T["ink"])

    def common(ex, draw, title, subtitle, w, h):
        rect(ex, draw, 22, 22, w-44, h-44, T["bg"], T["line"])
        if "知识百科" in title:
            text(ex, draw, title.split("知识百科")[0], 66, 55, 780, 88, 52, T["ink"], True)
            rect(ex, draw, 850, 48, 310, 91, T["green_fill"], T["green"])
            text(ex, draw, "知识百科", 874, 57, 262, 78, 52, T["green"], True, "center")
        else:
            rect(ex, draw, 66, 48, 290, 91, T["green_fill"], T["green"])
            text(ex, draw, "不同文档", 84, 57, 254, 78, 52, T["green"], True, "center")
            text(ex, draw, "应该怎样准备？", 390, 55, 1000, 88, 52, T["ink"], True)
        text(ex, draw, subtitle, 68, 151, w-136, 66, 29, T["muted"])

    def render_static(spec):
        width, height = spec["canvas"]["width"], spec["canvas"]["height"]
        _, theme = r.resolve_theme(spec)
        style_name, style = r.resolve_font_style(spec)
        ex = r.Excal(width, height, theme, style_name, style)
        image = Image.new("RGBA", (width*r.SCALE, height*r.SCALE), r.hex_rgba(T["bg"]))
        draw = ImageDraw.Draw(image)
        paths, pulses = [], []
        if spec["layout"] == "overview":
            common(ex, draw, spec["title"], "原文留好，模型提建议，检查后再写入", width, height)
            rect(ex, draw, 66, 232, 1668, 69, T["sand"], T["amber"])
            text(ex, draw, "入库前：普通资料转换后核对；复杂图文、扫描件和长文先交外部处理", 89, 250, 1622, 44, 28, T["amber"])
            nodes = spec["nodes"]
            for i, n in enumerate(nodes):
                x = 66+i*340
                card(ex, draw, n["title"], n["body"], x, 363, 300, 205, "amber" if i==3 else "green")
                pulses.append((x+6, 369, x+294, 562))
                if i<4:
                    points = [(x+300, 464), (x+340, 464)]
                    arrow(ex, draw, points);paths.append(points)
            text(ex, draw, "通过后应用", 1404, 319, 290, 40, 24, T["green"], True, "center")
            arrow(ex, draw, [(1160,568),(1160,638),(985,638),(985,705)])
            text(ex, draw, "需要复核", 1020, 648, 205, 43, 26, T["amber"], True)
            card(ex, draw, "人工看一看", "查原因、核证据\n接受后重新检查", 812, 705, 360, 185, "amber")
            arrow(ex, draw, [(1250,568),(1250,613),(1496,613),(1496,705)])
            text(ex, draw, "硬性违规", 1520, 648, 200, 43, 26, T["red"], True)
            card(ex, draw, "拒绝，不写入", "留下拒绝原因\n人工接受也不能绕过", 1307, 705, 415, 185, "red")
            card(ex, draw, "原文一直保留", "不是只留一份摘要\n有争议可以回查来源", 66, 705, 620, 185)
            rect(ex, draw, 66, 953, 1656, 218, T["white"])
            text(ex, draw, "写好之后怎样用？", 91, 974, 690, 51, 32, T["green"], True)
            labels = ["先查主题知识", "需要时回查原文", "带着依据回答"]
            for i, label in enumerate(labels):
                x=100+i*546
                text(ex, draw, label, x, 1051, 460, 58, 35, T["ink"], True, "center")
                if i<2:arrow(ex, draw, [(x+466,1078),(x+526,1078)])
            text(ex, draw, "由使用者或助手完成；接入其他问答平台，需另行导入与配置", 100, 1120, 1590, 42, 26, T["muted"])
            text(ex, draw, "图示是操作顺序，不代表每步自动执行。当前自动变更：新建页面、添加别名、追加日志", 67, 1213, 1655, 56, 26, T["muted"])
        else:
            for i,n in enumerate(spec["lanes"]):
                y=24+i*200
                card(ex, draw, n["title"], n["example"], 66, y, 320, 150, "green" if i==0 else "amber", 32)
                arrow(ex, draw, [(386,y+75),(440,y+75)])
                card(ex, draw, n["method"], n["detail"], 440, y, 655, 150, "green" if i==0 else "amber", 33)
                path=[(1095,y+75),(1183,y+75)]
                arrow(ex, draw, path);paths.append(path)
                text(ex, draw, n["check"], 1210, y+17, 495, 98, 29, T["ink"], True)
                pulses.append((446,y+6,1089,y+144))
        spec["_paths"],spec["_pulses"] = paths,pulses
        return ex,image.resize((width,height),Image.Resampling.LANCZOS).convert("RGB"),"paper",theme

    active_spec = None

    def animate_frame(base,idx,total,theme):
        frame=base.convert("RGBA");overlay=Image.new("RGBA",frame.size,(0,0,0,0));draw=ImageDraw.Draw(overlay)
        progress=idx/total
        for n, points in enumerate(active_spec["_paths"]):
            x,y=r.point_at_fraction(points,(progress+n*0.12)%1)
            r.draw_glow_dot(draw,x,y,theme["green"],theme,0.8)
        pulses=active_spec["_pulses"]
        rect_coords=pulses[min(len(pulses)-1,int(progress*len(pulses)))]
        r.pulse_rect(draw,rect_coords,theme["green"],progress*math.tau,12)
        frame.alpha_composite(overlay)
        return frame.convert("RGB")

    r.render_static,r.animate_frame=render_static,animate_frame
    # The stock finishing glow uses fixed template coordinates; our layout uses its own inset highlights.
    r.premium_finish=lambda base, theme, theme_name: base
    report_path=OUT/"validation.json"
    reports=json.loads(report_path.read_text()) if args.only and report_path.exists() else {}
    for filename in ["overview.json","document-routing.json"]:
        if args.only and filename != args.only+".json":
            continue
        active_spec=json.loads((HERE/filename).read_text())
        # A shared palette preserves stable text/background colors between frames
        # and avoids the stock writer's expensive independent RGB quantization.
        ex,base,_,theme=render_static(active_spec)
        stem=OUT/active_spec["basename"]
        png,gif,editable=(stem.with_suffix(s) for s in [".png",".gif",".excalidraw"])
        base.save(png,"PNG")
        ex.write(editable)
        palette=base.quantize(colors=128,method=Image.Quantize.FASTOCTREE)
        frames=[]
        count=active_spec["canvas"]["frames"]
        for i in range(count):
            frame=animate_frame(base,i,count,theme)
            frames.append(frame.quantize(palette=palette,dither=Image.Dither.NONE))
        frames[0].save(gif,save_all=True,append_images=frames[1:],duration=int(1000/active_spec["canvas"]["fps"]),loop=0,optimize=False)
        result={"png":str(png),"gif":str(gif),"excalidraw":str(editable),"elements":len(ex.elements)}
        result["verification"]=r.frame_diff_report(result["gif"])
        result["checks"]=r.check_outputs(result,active_spec)
        assert result["checks"]["ok"]
        reports[filename]=result
    (OUT/"validation.json").write_text(json.dumps(reports,ensure_ascii=False,indent=2)+"\n")
    print(json.dumps(reports,ensure_ascii=False,indent=2))
    r.render_static,r.animate_frame=original_static,original_animate
    r.premium_finish=original_finish


if __name__=="__main__":main()
