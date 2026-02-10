# Configuration Guide

This document provides detailed configuration documentation for TURBO. For a quick start, see the main [README.md](../README.md).

## Overview

The system uses three main YAML configuration files to specify deployment parameters, network addresses, resource allocation, and logging behavior. These files must be customized for your deployment environment.

## 1. Client Configuration — `config/client_config.yaml`

Configures the client-side (AV) components: camera streams, perception service clients, bandwidth allocator, and ping handler.

### Global Parameters

```yaml
DST_IP: 136.109.114.78              # Cloud server IP for ICMP pings
SLO_TIMEOUT: 200                     # Client-side SLO timeout (ms)
QUIC_SHM_SIZE: 50000000              # Shared memory region size (bytes, 50 MB)
MAX_LOG_ENTRIES: 100                 # Max records before spilling to Parquet
```

### Model Image Sizes

```yaml
model_image_size_map:
  tf_efficientdet_d1: [640, 640]
  tf_efficientdet_d2: [768, 768]
  tf_efficientdet_d4: [1024, 1024]
  tf_efficientdet_d6: [1280, 1280]
  tf_efficientdet_d7x: [1536, 1536]
```

Maps each EfficientDet variant to its native input resolution.

### Per-Service Client Configuration (`main_client_config_list`)

One entry per perception service. Each service has:

- **`service_id`**: Unique service identifier (1, 2, 3, ...)
- **`client_savedir`**: Directory for Parquet logs (e.g., `/home/user/experiment2-out/client`)
- **`camera_bidirectional_zmq_sockname`**: IPC socket to CameraDataStream (e.g., `ipc:///path/service1-camera-socket`)
- **`camera_stream_shmem_filename`**: SHM region name for raw camera frames (e.g., `service1-camera-shmem`)
- **`quic_rcv_zmq_sockname`**: Socket for sending images to QUIC client (e.g., `ipc:///path/car-server-outgoing-1`)
- **`quic_snd_zmq_sockname`**: Socket for receiving results from QUIC client (e.g., `ipc:///path/car-server-incoming-1`)
- **`quic_snd_shm_filename`**: SHM region for outgoing images (e.g., `client-service1-incoming-shm`)
- **`quic_rcv_shm_filename`**: SHM region for incoming results (e.g., `client-service1-outgoing-shm`)
- **`SLO_TIMEOUT_MS`**: Per-service SLO deadline (ms)

### Bandwidth Allocator Configuration (`bandwidth_allocator_config`)

```yaml
bandwidth_allocator_config:
  service_id_list: [1, 2, 3]
  t_SLO: 150                        # Solver's SLO constraint (ms)
  parquet_eval_dir: /path/to/full-eval  # Directory with pre-computed utility curves
  model_info_csv_path: /path/to/experiment_model_info.csv
  bidirectional_zmq_quic_sockname: ipc:///path/car-server-bw-service
  bidirectional_zmq_ping_handler_sockname: ipc:///path/ping-handler
  outgoing_zmq_client_socknames:   # PUB sockets to each Client
    - ipc:///path/main-client-1-bw-subscriber
    - ipc:///path/main-client-2-bw-subscriber
```

- **`t_SLO`**: Total latency SLO used by the LP solver (ms). Should match or be slightly tighter than `SLO_TIMEOUT`.
- **`parquet_eval_dir`**: Path to directory containing pre-computed utility curve Parquet files (generated offline).
- **`model_info_csv_path`**: CSV file mapping model configurations to transport size and runtime.

### Camera Stream Configuration (`camera_stream_config_list`)

One entry per USB camera:

```yaml
camera_stream_config_list:
  - camera_id: 1                    # Service ID
    usb_id: 0                       # USB device index (cv2.VideoCapture ID)
    camera_savedir: /path/to/logs
    bidirectional_zmq_sockname: ipc:///path/service1-camera-socket
    camera_stream_shmem_filename: service1-camera-shmem
    camera_np_size: [1080, 1920, 3]
```

- **`usb_id`**: The USB camera device index. Run `ls /dev/video*` to identify your cameras and configure the mapping.

### Ping Handler Configuration (`ping_handler_config`)

```yaml
ping_handler_config:
  dst_ip: 136.109.114.78            # IP address to ping (cloud server)
  ping_savedir: /path/to/logs
  bidirectional_zmq_sockname: ipc:///path/ping-handler
```

---

## 2. Server Configuration — `config/server_config_gcloud.yaml`

Configures the server-side (cloud) components: model servers and GPU assignments.

### Model Metadata (`server_model_list`)

Defines all available EfficientDet model checkpoints:

```yaml
server_model_list:
  - checkpoint_path: /home/user/av-models/tf_efficientdet_d2-waymo-open-dataset/.../epoch=9-step=419700.ckpt
    num_classes: 5
    image_size: [768, 768]
    base_model: "tf_efficientdet_d2"
  - checkpoint_path: /home/user/av-models/tf_efficientdet_d4-waymo-open-dataset/.../epoch=9-step=839400.ckpt
    num_classes: 5
    image_size: [1024, 1024]
    base_model: "tf_efficientdet_d4"
  ...
```

- **`checkpoint_path`**: Absolute path to the PyTorch Lightning checkpoint file.
- **`num_classes`**: Number of object classes (Waymo Open Dataset has 5: vehicle, pedestrian, cyclist, sign, unknown).
- **`base_model`**: Model variant name (must match `effdet` library naming).

### Per-Service Server Configuration (`server_config_list`)

One entry per service. Each ModelServer handles inference for one perception service:

```yaml
server_config_list:
  - service_id: 1
    server_log_savedir: /home/user/experiment2-out/server
    model_metadata_list: *model-list-ref  # Reference to server_model_list
    device: "cuda:0"                      # GPU assignment
    incoming_zmq_sockname: ipc:///path/remote-server-outgoing-1
    incoming_shm_filename: server-service1-outgoing-shm
    outgoing_zmq_sockname: ipc:///path/remote-server-incoming-1
    outgoing_shm_filename: server-service1-incoming-shm
    shm_filesize: 50000000
```

- **`device`**: PyTorch device string (e.g., `cuda:0`, `cuda:1`, `cpu`). Assign different GPUs to different services for parallelism.
- **`incoming_zmq_sockname`**: Socket for receiving images from QUIC server.
- **`outgoing_zmq_sockname`**: Socket for sending results back to QUIC server.

---

## 3. QUIC Configuration — `config/quic_config_client.yaml` / `config/quic_config_gcloud.yaml`

Configures the QUIC transport layer (Rust binaries: `quic_client` and `quic_server`).

### Paths and Timing

```yaml
zmq_pathdir: "/home/user/experiment2-out/zmq"  # Base directory for ZMQ IPC sockets
slo_timeout_ms: 100                            # QUIC-layer SLO timeout for frame dropping
junk_tx_loop_interval_ms: 100                  # Junk service transmission interval
logging_interval_ms: 500                       # Network stat logging interval
bw_update_interval_ms: 500                     # Bandwidth refresh loop interval
bw_polling_interval_ms: 200                    # How often BandwidthAllocator polls for updates
init_allocation: 100000000.0                   # Initial per-service bandwidth allocation (bytes/sec) before first solver run
max_junk_payload_Mb: 0.5                       # Junk service bandwidth limit (Mb/s), not payload size per send
junk_restart_interval_ms: 500                  # Interval before restarting junk service transmission after idle
```

- **`zmq_pathdir`**: All ZMQ socket names in the client/server YAML files must start with `ipc://<zmq_pathdir>/`.
- **`slo_timeout_ms`**: Timeout for dropping queued frames in the QUIC send loop (ms). Should be aligned with `SLO_TIMEOUT` in client config.

### Service List

```yaml
services: [1, 2, 3, 4]
enable_junk_service: True           # If True, the last service (4) is the junk service
```

- **`services`**: List of service IDs. If `enable_junk_service` is `True`, the highest ID is treated as the junk service (dummy data for bandwidth probing).

### Logging Paths

```yaml
quic_client_log_path: "/home/user/experiment2-out/quic-client-out"
quic_server_log_path: "/home/user/experiment2-out/quic-server-out"
```

Output directories for Rust-side Parquet logs (bandwidth stats, allocation logs, network logs, image context logs).

### Logging Flags (Client)

```yaml
client_enable_bw_stat_log: True                    # QUIC recovery metrics (RTT, CWND)
client_enable_allocation_stat_log: True            # Bandwidth allocations from solver
client_enable_network_stat_log: True               # Per-service TX/RX byte counts
client_enable_incoming_image_context_log: True     # Per-image trace (incoming)
client_enable_outgoing_image_context_log: True     # Per-image trace (outgoing)
```

### Logging Flags (Server)

```yaml
server_enable_bw_stat_log: True                    # Not used (no BW refresh on server)
server_enable_allocation_stat_log: True            # Not used (no allocations on server)
server_enable_network_stat_log: True               # Per-service TX/RX byte counts
server_enable_incoming_image_context_log: True     # Per-image trace (incoming)
server_enable_outgoing_image_context_log: True     # Per-image trace (outgoing)
```

**Note**: The `server_enable_bw_stat_log` and `server_enable_allocation_stat_log` flags exist for structural symmetry but do not produce logs on the server side (bandwidth refresh and allocation only happen on the client).

### Log Buffer Capacities

```yaml
image_context_log_capacity: 100     # Max records in memory before spilling to Parquet
bw_stat_log_capacity: 100
allocation_stat_log_capacity: 100
network_stat_log_capacity: 100
```

---

## Configuration Checklist

When deploying the system, ensure the following are configured:

### Client-side (`client_config.yaml`)

- [ ] `DST_IP` matches the cloud server's public IP
- [ ] `camera_stream_config_list[].usb_id` matches your USB camera device IDs
- [ ] All `ipc://` socket paths use the same base directory as QUIC config's `zmq_pathdir`
- [ ] `client_savedir` points to a writable directory with sufficient disk space
- [ ] `parquet_eval_dir` points to the directory containing pre-computed utility curve Parquet files
- [ ] `model_info_csv_path` points to the `experiment_model_info.csv` file

### Server-side (`server_config_gcloud.yaml`)

- [ ] `server_model_list[].checkpoint_path` points to valid EfficientDet checkpoint files
- [ ] `server_config_list[].device` assigns a unique GPU to each service (e.g., `cuda:0`, `cuda:1`, `cuda:2`)
- [ ] All `ipc://` socket paths use the same base directory as QUIC config's `zmq_pathdir`
- [ ] `server_log_savedir` points to a writable directory with sufficient disk space

### QUIC config (`quic/quic_config_*.yaml`)

- [ ] `zmq_pathdir` matches the base directory used in client and server configs
- [ ] `services` list includes all active service IDs (e.g., `[1, 2, 3]` for 3 cameras + `[4]` for junk if enabled)
- [ ] `quic_client_log_path` and `quic_server_log_path` point to writable directories
- [ ] `slo_timeout_ms` is aligned with `SLO_TIMEOUT_MS` in client config
