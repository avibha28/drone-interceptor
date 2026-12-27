# Autonomous Drone Interceptor (ArduPilot SITL + Gazebo Jetty)

A modular, physics-validated autonomous UAV interception, tracking, and guidance stack built on **ArduPilot Copter SITL**, **Gazebo Jetty (`gz-sim10`)**, **OpenCV 5.1 DNN (ONNX)**, and standard **MAVLink**.

Designed to benchmark guidance laws, optical zoom policies, Kalman blackout recovery, and edge vision detectors in real aerodynamics—before risking real hardware.

![Autonomous Drone Interceptor Hero](docs/linkedin_hero_option2.png)

---

## Verified Benchmark Results

Identical sim-clock-synchronized 3D crossing target: `4.5 m/s` East from `(-18, 35, 8)` m (ENU), `±2.0 m` vertical sinusoidal wave, `9.0 m/s` interceptor speed cap, `2.5 m` intercept radius.

![Verified 3D Intercept Benchmark Table](docs/benchmark_table_linkedin.png)

| Guidance Mode | Time | Path Length | Straightness* | Avg Closing | Cam Lock % | Notes |
|---|---:|---:|---:|---:|---:|---|
| **`lead_intercept`** *(default)* | **`5.86 s`** | **`34.2 m`** | **`1.013`** | **`6.30 m/s`** | `95.6%` | Exact quadratic collision course (**2.3× faster**, **56.5% shorter** than pure pursuit) |
| **`pn`** (True 3D PN, `N=4.0`) | `6.35 s` | `37.7 m` | `1.040` | `5.82 m/s` | `95.1%` | Smooth lead feedback for maneuvering targets |
| **`vision_kf_pn`** *(adaptive zoom)* | `11.29 s` | `63.6 m` | — | `3.28 m/s` | **`93.5%`** | Camera-only + 3D Kalman filter; overlays ground-truth PN from `39 m → 12 m` |
| **`pure_pursuit`** *(baseline)* | `13.49 s` | `79.1 m` | `1.478` | `2.75 m/s` | `100.0%` | Overshoots into a tail-chase S-curve |
| **`vision_kf_lead`** *(monocular)* | `23.64 s` | `116.4 m` | `1.248` | `1.56 m/s` | `58.0%` | Sensitive to noisy monocular pinhole range velocity |

*\*Straightness = Actual Path ÷ Straight-Line Distance (`1.000` = mathematically exact straight line).*

![4-Panel 3D Shortest-Path Benchmark](docs/shortest_path_benchmark.png)

---

## Architecture

![System Architecture](docs/fig_architecture_linkedin.png)

Every command to the flight controller uses standard **MAVLink (`SET_POSITION_TARGET_LOCAL_NED`)**, so the same autonomy code transfers directly to Pixhawk/Cube flight controllers with Jetson Orin Nano / Raspberry Pi 5 companion computers.

### Adaptive Optical Zoom (`2.8× → 1.7× → 1.0×`) + 3D Kalman Filter
![Adaptive Optical Zoom Comparison](docs/fig_adaptive_zoom_pair.png)

### Zero-PyTorch ONNX Detection & Defense-in-Depth Guardrails
![Before vs After ONNX Guardrails](docs/fig_safety_before_after.png)

---

## Repository Structure

```text
drone_interceptor/
├── interceptor/
│   ├── guidance.py            # Pure Pursuit, True 3D PN, Shortest-Path Lead, Optical-Seeker PN
│   ├── kalman_tracker.py      # 3D NED constant-velocity Kalman filter + blackout coasting
│   ├── camera_tracker.py      # Gazebo gimbal camera subscriber, HSV/ONNX/YOLO & AdaptiveZoomController
│   ├── target_spawner.py      # Moving target animation (hover, crossing, receding, weaving, circle)
│   ├── run_intercept.py       # Closed-loop MAVLink runner with /clock sync & safety floor
│   └── plot_benchmark.py      # 4-panel 3D trajectory, range & LOS-rate plotter
├── models/
│   ├── target_drone/          # High-visibility red/orange quadcopter target SDF
│   ├── target_drone_realistic/# 1.8× scaled Iris mesh SDF for neural detector testing
│   └── detectors/             # Place downloaded .onnx / .pt weights here (gitignored)
├── scripts/
│   ├── install_sitl_gazebo.sh # Ubuntu 26.04 (resolute) ArduPilot SITL + Gazebo Jetty installer
│   ├── fly_mission.py         # Baseline takeoff / waypoint / return / land validation script
│   ├── run_pursuit_benchmark.sh # Run any single mode or full 4-mode benchmark + plot
│   ├── run_pursuit.sh         # Quick-reference pursuit commands
│   └── generate_capabilities_ppt.py # Builds the 14-slide technical capabilities deck
└── docs/
    ├── Drone_Interceptor_Capabilities.pptx
    ├── benchmark_table_linkedin.png
    ├── fig_architecture_linkedin.png
    ├── fig_adaptive_zoom_pair.png
    ├── fig_safety_before_after.png
    ├── linkedin_hero_option2.png
    ├── linkedin_post.md
    ├── linkedin_article.md
    └── linkedin_article_ready.html
```

---

## Quickstart (Ubuntu 26.04 LTS / Gazebo Jetty / ArduPilot SITL)

### 1. Install ArduPilot SITL + Gazebo Jetty (`gz-sim10`)
```bash
bash scripts/install_sitl_gazebo.sh
```
Open a new terminal afterward so `~/.bashrc` loads `venv-ardupilot`, `sim_vehicle.py`, and Gazebo paths.

### 2. Launch Gazebo & ArduPilot SITL
**Terminal 1 — Gazebo physics world:**
```bash
gz sim -v4 -r iris_runway.sdf
```

**Terminal 2 — ArduPilot SITL:**
```bash
sim_vehicle.py -v ArduCopter -f gazebo-iris --model JSON --no-rebuild --map --console
```

### 3. Run Intercept Modes
```bash
# Run all 4 core modes back-to-back and generate the 3D comparison plot
bash scripts/run_pursuit_benchmark.sh all

# Or run a single mode with the live OpenCV camera HUD
bash scripts/run_pursuit_benchmark.sh lead_intercept --show
bash scripts/run_pursuit_benchmark.sh pn --show
bash scripts/run_pursuit_benchmark.sh pure_pursuit --show
bash scripts/run_pursuit_benchmark.sh vision_kf_pn --show
bash scripts/run_pursuit_benchmark.sh vision_kf_lead --show
```

### 4. Optional: Zero-PyTorch YOLOv11n ONNX Drone Detector
Download the upstream AGPL-3.0 `yolo11n_drone` ONNX weights (`greatkoko/drone-detection-yolo11n` on Hugging Face, ~11 MB) to `models/detectors/yolo11n_drone.onnx`:
```bash
mkdir -p models/detectors
curl -L -o models/detectors/yolo11n_drone.onnx \
  https://huggingface.co/greatkoko/drone-detection-yolo11n/resolve/main/best.onnx

~/venv-ardupilot/bin/python3 -m interceptor.run_intercept \
  --mode vision_kf_pn --detector onnx \
  --detector-model models/detectors/yolo11n_drone.onnx \
  --onnx-conf 0.18 \
  --target-sdf models/target_drone_realistic/model.sdf \
  --takeoff-alt 4.0 --target-start -5 20 10 --target-speed 2.0 \
  --zoom 2.5 --show
```

### 5. Optional: Faster RTL Returns in SITL
By default ArduCopter hovers 5 s (`RTL_LOIT_TIME=5000`) and runs Precision Landing checks (`PLND_ENABLED=1`). To skip the pause in MAVProxy:
```text
param set RTL_LOIT_TIME 0
param set PLND_ENABLED 0
```

---

## Documentation & Presentation
- **14-Slide Technical Deck:** [`docs/Drone_Interceptor_Capabilities.pptx`](docs/Drone_Interceptor_Capabilities.pptx) *(regenerate via `scripts/generate_capabilities_ppt.py`)*
- **LinkedIn Article & Posts:** [`docs/linkedin_article_ready.html`](docs/linkedin_article_ready.html) and [`docs/linkedin_post.md`](docs/linkedin_post.md)

---

## Purpose & Safety
This project is an independent research and educational simulation testbed built for lawful airspace safety, emergency deconfliction, cooperative aerial rendezvous, and autonomous GNC/vision benchmarking. No weaponization or kinetic payload code is included.

## License
- Project source code: choose your preferred license (e.g., MIT) before publishing.
- Optional downloaded `yolo11n_drone.onnx` weights are upstream AGPL-3.0 and are intentionally excluded via `.gitignore`.
