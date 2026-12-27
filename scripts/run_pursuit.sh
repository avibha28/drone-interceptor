cd /home/avibha28/Documents/drone_interceptor

# Run all 4 modes back-to-back and generate the 3D comparison plot
bash scripts/run_pursuit_benchmark.sh all

# Or run a single mode (add --show for the live camera HUD)
bash scripts/run_pursuit_benchmark.sh pure_pursuit --show
bash scripts/run_pursuit_benchmark.sh pn --show
bash scripts/run_pursuit_benchmark.sh lead_intercept --show
bash scripts/run_pursuit_benchmark.sh vision_kf_lead --show
# (Also supports vision_kf_pn and vision_pn. Logs and the generated benchmark_comparison.png are saved under logs/pursuit_runs/.)