"""
ECMWF IFS (open data, 0.25 deg ~ 25 km) -> 3-hourly rain / snow video for Uzbekistan, 3 Dec 2026.

Install:
    pip install ecmwf-opendata xarray cfgrib eccodes matplotlib cartopy numpy
    (ffmpeg must be installed)
Run:
    python ecmwf_uz_video.py
"""
import os
import subprocess
import numpy as np
import xarray as xr
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap, BoundaryNorm
import cartopy.crs as ccrs
import cartopy.feature as cfeature
from ecmwf.opendata import Client

# ---------------- settings ----------------
# All three can be set from the environment (used by GitHub Actions):
#   RUN_DATE=2026-12-01 RUN_TIME=0 TARGET_DATE=2026-12-03 python ecmwf_uz_video.py
from datetime import datetime
RUN_DATE = os.environ.get("RUN_DATE", "2026-12-01")        # model run date (YYYY-MM-DD)
RUN_TIME = int(os.environ.get("RUN_TIME", "0"))            # 0 or 12 (UTC)
TARGET_DATE = os.environ.get("TARGET_DATE", "2026-12-03")  # day to draw (UTC)
_run = datetime.fromisoformat(f"{RUN_DATE}T{RUN_TIME:02d}:00")
_day = datetime.fromisoformat(f"{TARGET_DATE}T00:00")
TARGET_DAY_START_STEP = int((_day - _run).total_seconds() // 3600)  # 3-hourly steps exist up to +144 h
TARGET_DAY_END_STEP = TARGET_DAY_START_STEP + 24
EXTENT = [55.5, 73.5, 36.5, 46.0]  # lon min/max, lat min/max (Uzbekistan)

steps = list(range(TARGET_DAY_START_STEP - 3, TARGET_DAY_END_STEP + 1, 3))  # +previous step for differencing
os.makedirs("frames", exist_ok=True)

# ---------------- download ----------------
if not os.path.exists("data.grib2"):
    Client(source="ecmwf").retrieve(
        date=RUN_DATE, time=RUN_TIME, stream="oper", type="fc",
        step=steps, param=["tp", "sf"], target="data.grib2",
    )

def load(short):
    return xr.open_dataset(
        "data.grib2", engine="cfgrib",
        backend_kwargs={"filter_by_keys": {"shortName": short}, "indexpath": ""},
    )[short]

tp = load("tp") * 1000.0  # m -> mm (accumulated from start of run)
sf = load("sf") * 1000.0  # snowfall, water equivalent, mm

# ---------------- style (from your legend) ----------------
bounds = [0.1, 0.5, 1, 2, 5, 10, 20, 1000]
rain_cols = ["#6fd3f5", "#1e90ff", "#1f4fff", "#98e68a", "#5cb85c", "#ffee00", "#ffaa70"]
snow_cols = ["#e3d6f8", "#c49bf0", "#a35de0", "#5b1fb0", "#8f6fd0", "#7fc4b0", "#7ff0a5"]
rain_cmap = ListedColormap(rain_cols)
snow_cmap = ListedColormap(snow_cols)
norm = BoundaryNorm(bounds, rain_cmap.N)
labels = ["0.1–0.5\nJuda kuchsiz", "0.5–1\nKuchsiz", "1–2\nO'rtacha", "2–5\nKuchli",
          "5–10\nJuda kuchli", "10–20\nJadal", ">20\nEkstremal"]

def draw_legend(fig, y, title, cols, icon):
    fig.text(0.04, y + 0.03, f"{icon} {title} (mm/3soat)", color="white", fontsize=13, weight="bold")
    w = 0.12
    for i, c in enumerate(cols):
        x = 0.30 + i * (w + 0.008)
        fig.patches.append(plt.Rectangle((x, y + 0.012), w, 0.035, transform=fig.transFigure,
                                         color=c, zorder=5))
        fig.text(x + w / 2, y - 0.025, labels[i], color="white", ha="center", va="center", fontsize=8)

# ---------------- frames ----------------
step_vals = (tp.step.values / np.timedelta64(1, "h")).astype(int)
frame_no = 0
for s in range(TARGET_DAY_START_STEP, TARGET_DAY_END_STEP + 1, 3):
    i_now = int(np.where(step_vals == s)[0][0])
    i_prev = int(np.where(step_vals == s - 3)[0][0])
    tot = (tp.isel(step=i_now) - tp.isel(step=i_prev)).clip(min=0)
    snow = (sf.isel(step=i_now) - sf.isel(step=i_prev)).clip(min=0)
    rain = (tot - snow).clip(min=0)
    rain = rain.where(rain >= 0.1)
    snow = snow.where(snow >= 0.1)

    lon, lat = tp.longitude.values, tp.latitude.values
    fig = plt.figure(figsize=(12, 9), facecolor="#0b1020")
    ax = fig.add_axes([0.03, 0.22, 0.94, 0.72], projection=ccrs.PlateCarree())
    ax.set_extent(EXTENT)
    ax.add_feature(cfeature.LAND, facecolor="#2f5d34")
    ax.add_feature(cfeature.OCEAN, facecolor="#1b3a5c")
    ax.add_feature(cfeature.BORDERS.with_scale("10m"), edgecolor="white", linewidth=1.0)
    ax.add_feature(cfeature.COASTLINE.with_scale("10m"), edgecolor="white", linewidth=0.6)
    ax.pcolormesh(lon, lat, rain.values, cmap=rain_cmap, norm=norm, transform=ccrs.PlateCarree(), zorder=3)
    ax.pcolormesh(lon, lat, snow.values, cmap=snow_cmap, norm=norm, transform=ccrs.PlateCarree(), zorder=4)
    gl = ax.gridlines(draw_labels=True, linewidth=0.3, color="white", alpha=0.4)
    gl.xlabel_style = gl.ylabel_style = {"color": "white", "size": 8}

    valid_utc = np.datetime64(f"{RUN_DATE}T{RUN_TIME:02d}:00") + np.timedelta64(s, "h")
    local = valid_utc + np.timedelta64(5, "h")  # Tashkent UTC+5
    fig.text(0.5, 0.965,
             f"ECMWF IFS 0.25° | Yog'in va qor, mm/3soat | {str(valid_utc)[:16]} UTC ({str(local)[:16]} Toshkent)",
             color="white", ha="center", fontsize=14, weight="bold")
    draw_legend(fig, 0.12, "Yomg'ir", rain_cols, "☔")
    draw_legend(fig, 0.04, "Qor", snow_cols, "❄")
    fig.savefig(f"frames/f{frame_no:03d}.png", dpi=110, facecolor=fig.get_facecolor())
    plt.close(fig)
    frame_no += 1

subprocess.run([
    "ffmpeg", "-y", "-framerate", "1.5", "-i", "frames/f%03d.png",
    "-c:v", "libx264", "-pix_fmt", "yuv420p", f"ecmwf_uz_{TARGET_DATE}.mp4",
], check=True)
print(f"Done: ecmwf_uz_{TARGET_DATE}.mp4")
