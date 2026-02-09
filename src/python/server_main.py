"""Server-side process orchestrator for the AV bandwidth sharing experiment.

Reads a YAML configuration file and launches one ModelServer process per perception
service in a multiprocessing Pool. Each ModelServer loads EfficientDet model variants
onto its assigned GPU and waits for inference requests from the QUIC server.

Manages graceful shutdown via ZMQ kill-switch sockets: on SIGINT, it broadcasts
termination signals to all ModelServer processes and waits for them to flush their
logged data to Parquet files before exiting.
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

from server import ModelServer, ModelServerConfig
from exceptions import ResourceError

logger = logging.getLogger("server_main")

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

    proc_results = []
    kill_switches = []

    def run_server(server_config):
        return ModelServer(server_config).main_loop()

    num_server_processes = len(config_doc["server_config_list"])
    logger.info("Initializing process pool with %d ModelServer processes", num_server_processes)

    zmq_context = zmq.Context()
    with Pool(processes=num_server_processes) as pool:
        early_abort = False
        signal_exit = False

        def err_callback(err):
            """Handle process pool errors by terminating all ModelServer processes."""
            nonlocal early_abort  # Use nonlocal instead of global
            logger.error("EARLY ABORT DETECTED. ModelServer process error occurred:")
            logger.error("Error type: %s", type(err).__name__)
            logger.error("Error message: %s", str(err))
            logger.error("Traceback:\n%s", traceback.format_exc())
            logger.error("Terminating all ModelServer processes")
            pool.terminate()
            early_abort = True
            raise err

        def signal_handler(sig, frame):
            """Handle SIGINT (Ctrl+C) by initiating graceful shutdown."""
            nonlocal signal_exit  # Use nonlocal instead of global
            logger.info("Caught signal %s. Initiating graceful shutdown...", sig)
            signal_exit = True

        signal.signal(signal.SIGINT, signal_handler)

        # Start all ModelServer processes
        logger.info("Starting %d ModelServer processes", num_server_processes)
        for i, server_config_doc in enumerate(config_doc["server_config_list"]):
            server_config = ModelServerConfig(**server_config_doc)
            logger.debug(
                "Launching ModelServer %d/%d: service_id=%d, device=%s",
                i + 1,
                num_server_processes,
                server_config.service_id,
                server_config.device
            )

            proc_results.append(
                pool.apply_async(
                    run_server, [server_config], error_callback=err_callback
                )
            )

            # Create ZMQ kill switch for graceful shutdown signaling
            kill_switch = zmq_context.socket(zmq.PUB)
            kill_switch.connect(server_config.zmq_kill_switch_sockname)
            kill_switches.append(kill_switch)

        logger.info("All ModelServer processes started. Monitoring for shutdown signal (Ctrl+C)...")

        # Main monitoring loop - wait for shutdown signal or process error
        heartbeat_interval_seconds = 5
        while True:
            if early_abort:
                logger.error("ModelServer process error detected. Aborting experiment.")
                raise ResourceError("One or more ModelServer processes failed. Check logs for details.")
            elif signal_exit:
                logger.info("Shutdown signal received. Beginning graceful shutdown...")
                break

            # Sleep and provide periodic heartbeat
            time.sleep(heartbeat_interval_seconds)

        # Send termination signal to all ModelServer processes via ZMQ kill switches
        logger.info("Sending ABORT signal to %d ModelServer processes", len(kill_switches))
        for i, kill_switch in enumerate(kill_switches):
            kill_switch.send_string("ABORT")
            logger.debug("Sent ABORT to ModelServer %d/%d", i + 1, len(kill_switches))

        # Wait for all ModelServer processes to complete (they will flush logs and release GPU memory)
        logger.info("Waiting for %d ModelServer processes to complete...", len(proc_results))
        for i, future in enumerate(proc_results):
            logger.debug("Waiting for ModelServer process %d/%d to complete", i + 1, len(proc_results))
            future.get()

    logger.info("All ModelServer processes terminated successfully. Experiment finished.")
