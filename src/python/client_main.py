"""Client-side process orchestrator for the AV bandwidth sharing experiment.

Reads a YAML configuration file and launches all client-side components as separate
processes in a multiprocessing Pool:
  - CameraDataStream processes (one per USB camera / perception service)
  - Client processes (one per service, handling preprocessing and QUIC send/receive)
  - BandwidthAllocator process (solves LP-based bandwidth allocation)
  - PingHandler process (measures RTT to the remote server)

Manages graceful shutdown via ZMQ kill-switch sockets: on SIGINT, it broadcasts
termination signals to all child processes and waits for them to complete. Each
process spills its logged data to Parquet files before exiting.
"""

from datetime import datetime
import logging
import logging.config
from logging import FileHandler
from pathlib import Path
import signal
import traceback
import yaml
from multiprocessing import Pool, Queue, Pipe
import time
import os
import argparse

import zmq

from bandwidth_allocator import BandwidthAllocator, BandwidthAllocatorConfig
from camera_stream.camera_data_stream import CameraDataStream, CameraDataStreamConfig
from client import Client, ClientConfig
from ping_handler.ping_handler import PingHandler, PingHandlerConfig
from util.plotting_main import MainPlotter, MainPlotterConfig
from exceptions import ResourceError

logger = logging.getLogger("client_main")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-c",
        "--config_path",
        type=str,
        required=True,
        help="path to server config file",
    )

    args = parser.parse_args()

    config_doc = None
    with open(args.config_path) as stream:
        config_doc = yaml.safe_load(stream)

    if config_doc["logging_config_filepath"] is not None:
        log_config = None
        with open(config_doc["logging_config_filepath"]) as stream:
            log_config = yaml.safe_load(stream)

        logging.config.dictConfig(log_config)

    logger.info("experiment starting.")

    proc_results = []  # List of (process_name, AsyncResult)
    kill_switches = []

    def run_camera_process(camera_config):
        return CameraDataStream(camera_config).main_loop()

    def run_bandwidth_allocator(bw_config):
        return BandwidthAllocator(bw_config).main_loop()

    def run_main_client(client_config):
        return Client(client_config).main_loop()

    def run_plotter(plotter_config):
        return MainPlotter(plotter_config).main_loop()

    def run_ping_handler(ping_config):
        return PingHandler(ping_config).main_loop()

    # Calculate total number of processes needed
    # Breakdown: N cameras + N clients + 1 bandwidth allocator + 1 ping handler + headroom
    num_camera_processes = len(config_doc["camera_stream_config_list"])
    num_client_processes = len(config_doc["main_client_config_list"])
    num_infrastructure_processes = 2  # bandwidth allocator + ping handler
    process_pool_headroom = 10  # Extra capacity for async tasks
    total_processes = (
        num_camera_processes
        + num_client_processes
        + num_infrastructure_processes
        + process_pool_headroom
    )

    logger.info(
        "Initializing process pool: cameras=%d, clients=%d, infrastructure=%d, headroom=%d, total=%d",
        num_camera_processes,
        num_client_processes,
        num_infrastructure_processes,
        process_pool_headroom,
        total_processes
    )

    zmq_context = zmq.Context()
    with Pool(processes=total_processes) as pool:
        early_abort = False
        signal_exit = False

        def err_callback(err):
            """Handle process pool errors by terminating all processes."""
            global early_abort
            logger.error("EARLY ABORT DETECTED. Process error occurred:")
            logger.error("Error type: %s", type(err).__name__)
            logger.error("Error message: %s", str(err))
            logger.error("Traceback:\n%s", traceback.format_exc())
            logger.error("Terminating process pool due to error")
            pool.terminate()
            early_abort = True
            raise err

        def signal_handler(sig, frame):
            """Handle SIGINT (Ctrl+C) by initiating graceful shutdown."""
            global signal_exit
            logger.info("Caught signal %s. Initiating graceful shutdown...", sig)
            signal_exit = True

        signal.signal(signal.SIGINT, signal_handler)

        # Start all camera processes first
        logger.info("Starting %d camera stream processes", num_camera_processes)
        for camera_config_doc in config_doc["camera_stream_config_list"]:
            camera_config = CameraDataStreamConfig(**camera_config_doc)
            logger.debug("Launching camera process for service_id=%d, usb_id=%d",
                        camera_config.camera_id, camera_config.usb_id)
            proc_name = f"Camera-{camera_config.camera_id}"
            proc_results.append((
                proc_name,
                pool.apply_async(
                    run_camera_process, [camera_config], error_callback=err_callback
                )
            ))

        # Wait for camera processes to initialize (USB device detection and first frame capture)
        # This sleep ensures cameras are ready before clients try to connect to them
        camera_init_delay_seconds = 10
        logger.info("Waiting %d seconds for camera processes to initialize...", camera_init_delay_seconds)
        time.sleep(camera_init_delay_seconds)
        logger.info("Camera initialization period complete, starting client processes")

        # Start all client processes
        logger.info("Starting %d client processes", num_client_processes)
        for client_config_doc in config_doc["main_client_config_list"]:
            client_config = ClientConfig(**client_config_doc)
            logger.debug("Launching client process for service_id=%d", client_config.service_id)

            proc_name = f"Client-{client_config.service_id}"
            proc_results.append((
                proc_name,
                pool.apply_async(
                    run_main_client, [client_config], error_callback=err_callback
                )
            ))

            # Create ZMQ kill switch for graceful shutdown signaling
            kill_switch = zmq_context.socket(zmq.PUB)
            kill_switch.connect(client_config.zmq_kill_switch_sockname)
            kill_switches.append(kill_switch)

        # Start bandwidth allocator process
        logger.info("Starting bandwidth allocator process")
        bw_allocator_config = BandwidthAllocatorConfig(
            **config_doc["bandwidth_allocator_config"]
        )
        proc_results.append((
            "BandwidthAllocator",
            pool.apply_async(
                run_bandwidth_allocator,
                [bw_allocator_config],
                error_callback=err_callback,
            )
        ))

        # Create kill switch for bandwidth allocator
        bw_allocator_kill_switch = zmq_context.socket(zmq.PUB)
        bw_allocator_kill_switch.connect(bw_allocator_config.zmq_kill_switch_sockname)
        kill_switches.append(bw_allocator_kill_switch)

        # Start ping handler process for RTT measurement
        logger.info("Starting ping handler process")
        ping_handler_config = PingHandlerConfig(**config_doc["ping_handler_config"])
        proc_results.append((
            "PingHandler",
            pool.apply_async(
                run_ping_handler, [ping_handler_config], error_callback=err_callback
            )
        ))

        logger.info("All processes started. Monitoring for shutdown signal (Ctrl+C)...")

        # Main monitoring loop - wait for shutdown signal or process error
        heartbeat_interval_seconds = 5
        while True:
            if early_abort:
                logger.error("Process error detected. Aborting experiment.")
                raise ResourceError("One or more processes failed. Check logs for details.")
            if signal_exit:
                logger.info("Shutdown signal received. Beginning graceful shutdown...")
                break

            # Sleep and provide periodic heartbeat log
            time.sleep(heartbeat_interval_seconds)

        # Send termination signal to all processes via ZMQ kill switches
        logger.info("Sending ABORT signal to %d processes via kill switches", len(kill_switches))
        for i, kill_switch in enumerate(kill_switches):
            kill_switch.send_string("ABORT")
            logger.debug("Sent ABORT to kill switch %d/%d", i + 1, len(kill_switches))

        # Wait for all processes to complete gracefully (they will flush logs to disk)
        logger.info("Waiting for %d processes to complete...", len(proc_results))
        remaining = list(proc_results)
        poll_interval_seconds = 2
        while remaining:
            still_remaining = []
            for name, future in remaining:
                if future.ready():
                    if future.successful():
                        logger.info("Process '%s' has terminated successfully.", name)
                    else:
                        logger.warning("Process '%s' has terminated with an error.", name)
                else:
                    still_remaining.append((name, future))
            remaining = still_remaining
            if remaining:
                remaining_names = [name for name, _ in remaining]
                logger.info("Still waiting on %d process(es): %s", len(remaining), remaining_names)
                time.sleep(poll_interval_seconds)

    logger.info("All processes terminated. Experiment finished.")
