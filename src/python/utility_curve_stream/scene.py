"""Per-scenario evaluation harness for utility curves and bandwidth allocation.

Scene manages utility curve generation and allocation evaluation for a specific driving
scenario. It caches computed utility curves per (scenario, timestamp, RTT, SLO) to avoid
recomputation, and provides methods to evaluate allocations, sweep bandwidth ranges, and
visualize results. Used primarily for offline analysis comparing different allocation
strategies against ground-truth utility curves.
"""

from typing import List
from matplotlib import pyplot as plt
import numpy as np
from polars import mean
from tqdm import tqdm
from utility_curve_stream.frame import Frame, display_plots_in_grid
from utility_curve_stream.allocators.lp_allocator import LPAllocator
from utility_curve_stream.utility_curve_policies.optimal_utility_curve_policy import (
    OptimalUtilityCurvePolicy,
)
from utility_curve_stream.utility_curve_policies.utility_curve_policy import (
    UtilityCurvePolicy,
)



class Scene:
    def __init__(
        self,
        scenario_id,
        df,
        true_curve_policy: UtilityCurvePolicy = OptimalUtilityCurvePolicy(),
        baseline_allocator=LPAllocator(),
        frame_limit=None,
        cache=None,
    ):
        """
        Initialize the Scene with a specific scenario ID and utility curve policy.

        Parameters:
        - scenario_id (str): The ID of the scenario to evaluate.
        - df (pd.DataFrame): The raw utility DataFrame.
        - t_RTT (float): The round-trip time in milliseconds.
        - t_SLO (float): The latency SLO in milliseconds.
        - baseline_allocation_fn (function): The optimization function that takes a total bandwidth and dictionary
                                     of camera names to AbstractUtilityCurve instances
                                     and returns a dictionary of camera names to bandwidth allocation, along with total predicted utility.
        - policy (UtilityCurvePolicy): The policy to use for generating utility curves.
        - frame_limit (int, optional): The maximum number of frames to evaluate.
        - cache (dict, optional): A dictionary to store pre-computed values for faster evaluation.
        """
        self.df = df
        self.scenario_id = scenario_id
        self.true_curve_policy = true_curve_policy
        self.frame_limit = frame_limit
        # self.bandwidth = bandwidth
        # self.t_RTT = t_RTT
        # self.t_SLO = t_SLO
        self.baseline_allocator = baseline_allocator
        self.cache = cache

        if cache is not None and scenario_id in cache:
            cache_dict = cache[scenario_id]
            if "true_utility_curves" in cache_dict:
                self.true_utility_curves = cache_dict["true_utility_curves"]
            if "optimal_average_utilities_over_time" in cache_dict:
                self.optimal_average_utilities_over_time = cache_dict[
                    "optimal_average_utilities_over_time"
                ]
            if "true_allocations_over_time" in cache_dict:
                self.true_allocations_over_time = cache_dict[
                    "true_allocations_over_time"
                ]
        else:
            # Always compute the values
            # Compute the true/best baseline utilities and allocations
            self.true_utility_curves = self.true_curve_policy.generate_utility_curves(
                self.df, self.scenario_id, frame_limit=self.frame_limit
            )
            # self.optimal_average_utilities_over_time, self.true_allocations_over_time = self._eval_utilities_and_allocations(self.true_utility_curves, self.bandwidth, self.baseline_allocator)
            # self.true_utilities_over_time, self.true_allocations_over_time = self._eval_utilities_and_allocations(self.true_utility_curves, self.bandwidth, self.baseline_allocator)

            # If cache is not None, store in the cache
            if cache is not None:
                cache[scenario_id] = {
                    "true_utility_curves": self.true_utility_curves,
                    "optimal_average_utilities_over_time": self.optimal_average_utilities_over_time,
                    "true_allocations_over_time": self.true_allocations_over_time,
                }

    def get_local_model_utility_timestamp(
        self, local_model, target_timestamp: int, t_RTT, t_SLO
    ):
        average_expected_utilities_over_time = (
            {}
        )  # Utilities as predicted by the solver
        allocations_over_time = (
            {}
        )  # dict to store bandwidth allocations for each timestamp

        # if the targeted timestamp is not in utility_curves, use the timestamp closest to it that is still before the targeted timestamp
        timestamp = -1e9
        camera_curves = None
        for ts, cc in self.true_utility_curves.items():
            if (
                abs(ts - target_timestamp) < abs(timestamp - target_timestamp)
                and ts <= target_timestamp
            ):
                timestamp = ts
                camera_curves = cc

        # Get the concrete utility curves for the current RTT and SLO
        # TODO(hwei): might need to optimize this, may be too slow; try to optimize get function, or call eval_utilities_and_allocations_timestamp in advance.
        concrete_curves = {
            camera: curve.get(t_RTT=10 * t_SLO, t_SLO=t_SLO)
            for camera, curve in camera_curves.items()
        }

        allocs_over_time_for_timestamp = {}
        for camera in concrete_curves.keys():
            relevant_curve = concrete_curves[camera]
            model_name, model_utility = relevant_curve.lookup(0)
            allocs_over_time_for_timestamp[camera.value] = (
                0,
                model_name,
                model_utility,
            )
        # allocations_over_time[timestamp] = allocs_over_time_for_timestamp

        return timestamp, allocs_over_time_for_timestamp

    def eval_utilities_and_allocations_timestamp(
        self, bandwidth, target_timestamp: int, t_RTT, t_SLO
    ):
        """
        Run the scenario, using the specified data for each frame.

        Parameters:
        - utility_curves (dict): A dictionary of utility curves.
        - allocation_fn (function): The optimization function that takes a total bandwidth and dictionary
                                    of camera names to AbstractUtilityCurve instances
                                    and returns a dictionary of camera names to bandwidth allocation, along with total predicted utility.

        Returns:
        - average_expected_utilities_over_time (dict): For each timestamp, the average utility across services as predicted by the solver (what it got trying to maximize its utility curves)
        - allocations_over_time (dict): For each timestamp, a dict containing the amount of bandwidth allocated to each camera, and the expected model at that bandwidth.
        """
        average_expected_utilities_over_time = (
            {}
        )  # Utilities as predicted by the solver
        allocations_over_time = (
            {}
        )  # dict to store bandwidth allocations for each timestamp

        # if the targeted timestamp is not in utility_curves, use the timestamp closest to it that is still before the targeted timestamp
        timestamp = -1e9
        camera_curves = None
        for ts, cc in self.true_utility_curves.items():
            if (
                abs(ts - target_timestamp) < abs(timestamp - target_timestamp)
                and ts <= target_timestamp
            ):
                timestamp = ts
                camera_curves = cc

        # Get the concrete utility curves for the current RTT and SLO
        # TODO(hwei): might need to optimize this, may be too slow; try to optimize get function, or call eval_utilities_and_allocations_timestamp in advance.
        concrete_curves = {
            camera: curve.get(t_RTT=t_RTT, t_SLO=t_SLO)
            for camera, curve in camera_curves.items()
        }

        # Apply the optimization function to get bandwidth allocations
        allocation = self.baseline_allocator.allocate(bandwidth, concrete_curves)

        # Compute total utility
        average_expected_utility = 0
        for camera, alloc_info in allocation.items():
            relevant_curve = concrete_curves[camera]
            bandwidth_allocated = alloc_info["bandwidth_allocated"]
            average_expected_utility += alloc_info["expected_utility"]

        if len(allocation) == 0:
            # Debugging output
            print(
                f"Detected empty allocation. Debug info: Allocation: {allocation}, Concrete Curves: {concrete_curves}, Timestamp: {timestamp}"
            )
            return None, None, None

        average_expected_utility /= len(allocation)
        # average_expected_utilities_over_time[timestamp] = average_expected_utility

        allocs_over_time_for_timestamp = {}
        for camera, alloc_info in allocation.items():
            relevant_curve = concrete_curves[camera]
            bandwidth_allocated = alloc_info["bandwidth_allocated"]
            model_name, model_utility = relevant_curve.lookup(bandwidth_allocated)
            assert (
                alloc_info["expected_utility"] == model_utility
            ), f'Model utility mismatch: {alloc_info["expected_utility"]} != {model_utility}'
            allocs_over_time_for_timestamp[camera.value] = (
                bandwidth_allocated,
                model_name,
                model_utility,
            )
        # allocations_over_time[timestamp] = allocs_over_time_for_timestamp

        return timestamp, average_expected_utility, allocs_over_time_for_timestamp

    def evaluate_scene(
        self,
        allocator,
        eval_utility_policy,
        smooth_order=False,
        show_model_index=False,
        custom_title=None,
    ):
        """
        Evaluate the utility curves dynamically over time.

        Parameters:
        - allocator (AllocatorFn): The optimization function that takes a total bandwidth and dictionary
                                    of camera names to AbstractUtilityCurve instances
                                    and returns a dictionary of camera names to bandwidth allocation, along with total predicted utility.
        - eval_utility_policy (UtilityCurvePolicy): The policy to evaluate for generating utility curves.
        - smooth_order (bool, optional): If True, orders the bars by frequency of allocation to create a smoother figure. Default is False.
        - show_model_index (bool, optional): If True, displays the model index on each sub-bar if it changes from the previous timestamp. Default is False.

        Returns:
        - fig (matplotlib.figure.Figure): The figure object containing the plot.
        - metadata (dictionary): contains metadata about the evaluation.
        """
        raise DeprecationWarning("This method is deprecated. Use eval_utilities_and_allocations_timestamp instead.")
        # If policy being evaluated matches the optimal selected policy and eval allocator matches baseline allocator, DON'T recompute the curves or re-solv -> same solutions!
        if self.true_curve_policy == eval_utility_policy:
            eval_utility_curves = self.true_utility_curves
            print("loaded curves from cache")
        else:
            eval_utility_curves = eval_utility_policy.generate_utility_curves(
                self.df, self.scenario_id, frame_limit=self.frame_limit
            )

        if (
            self.true_curve_policy == eval_utility_policy
            and self.baseline_allocator == allocator
        ):
            eval_average_expected_utilities_over_time, eval_allocations_over_time = (
                self.optimal_average_utilities_over_time,
                self.true_allocations_over_time,
            )
            print("loaded solution from cache")
        else:
            eval_average_expected_utilities_over_time, eval_allocations_over_time = (
                self._eval_utilities_and_allocations(
                    eval_utility_curves, self.bandwidth, allocator
                )
            )

        # Model name set to be used for the legend.
        eval_model_name_set = set()

        # Compute the actual utility (using the true utility curves to lookup bandwidth).
        eval_average_actual_utilities_over_time = {}
        for timestamp, alloc_dict in tqdm(
            eval_allocations_over_time.items(), "Computing Actual Utility"
        ):
            # Concretize the abstract curves
            concrete_true_curves = {
                camera: curve.get(t_RTT=self.t_RTT, t_SLO=self.t_SLO)
                for camera, curve in self.true_utility_curves[timestamp].items()
            }

            eval_average_actual_utilities_over_time[timestamp] = 0
            num_cameras = 0
            for camera, (alloc_bw, model_name) in alloc_dict.items():
                num_cameras += 1
                eval_average_actual_utilities_over_time[
                    timestamp
                ] += concrete_true_curves[camera].lookup(alloc_bw)[1]
                eval_model_name_set.add(model_name)
            eval_average_actual_utilities_over_time[timestamp] /= num_cameras

        # Determine order of cameras
        camera_names = list(
            eval_allocations_over_time[0].keys()
        )  # Assume all timestamps have the same cameras

        if smooth_order:
            # Count frequency of allocation for each camera
            camera_freq = {camera: 0 for camera in camera_names}
            for timestamp, alloc_dict in eval_allocations_over_time.items():
                for camera, (allocated_bw, model_name) in alloc_dict.items():
                    if allocated_bw > 0:
                        camera_freq[camera] += 1

            # Sort cameras by frequency in descending order
            camera_names = sorted(
                camera_names, key=lambda c: camera_freq[c], reverse=True
            )

        # Plotting
        fig, ax1 = plt.subplots(figsize=(10, 6))

        # X axis is the timestep id
        x = np.arange(len(eval_allocations_over_time))
        bar_width = 1.0  # Set bar width to 1.0 to remove padding

        # Prepare data for stacked bar plot
        bottom = np.zeros(len(x))

        # possible_model_names = list(list(self.true_utility_curves[0].values())[0].get_model_names())
        # all_model_name_lists = [val.get_model_names() for val in eval_utility_curves.values()]
        # possible_model_names = sorted(list(set(item for sublist in all_model_name_lists for item in sublist)))
        possible_model_names = sorted(list(eval_model_name_set))

        for camera in camera_names:
            bandwidth_allocations = [
                allocations[camera][0]
                for _, allocations in eval_allocations_over_time.items()
            ]
            model_names = [
                allocations[camera][1]
                for _, allocations in eval_allocations_over_time.items()
            ]
            bars = ax1.bar(
                x,
                bandwidth_allocations,
                width=bar_width,
                bottom=bottom,
                label=camera.name,
            )

            # Add text labels for model index if the flag is enabled
            if show_model_index:
                last_model_name = None
                for j, bar in enumerate(bars):
                    current_model_name = model_names[j]
                    if current_model_name != last_model_name and bar.get_height() > 0:
                        current_model_index = possible_model_names.index(
                            current_model_name
                        )
                        ax1.text(
                            bar.get_x() + bar.get_width() / 2,
                            bar.get_height() / 2 + bar.get_y(),
                            f"{current_model_index}",
                            ha="center",
                            va="center",
                            color="black",
                        )
                        last_model_name = current_model_name

                # Add the legend
                model_legend_text = "\n".join(
                    [f"{idx}: {name}" for idx, name in enumerate(possible_model_names)]
                )
                plt.figtext(
                    0.99,
                    0.01,
                    model_legend_text,
                    horizontalalignment="right",
                    fontsize=8,
                    bbox=dict(
                        facecolor="white", edgecolor="black", boxstyle="round,pad=0.3"
                    ),
                )

            bottom += bandwidth_allocations

        ax1.set_xlabel("Timestep ID")
        ax1.set_ylabel("Allocated Bandwidth (Mbps)")
        ax1.set_ylim(0, self.bandwidth)

        if custom_title is not None:
            ax1.set_title(custom_title)
        else:
            ax1.set_title(
                f"Scenario ID: {self.scenario_id[:4]}...{self.scenario_id[-4:]}, Utility Policy: {str(eval_utility_policy)}, Alloc: {str(allocator)}"
            )
        ax1.legend(loc="upper left")

        # Plotting utilities over time on the secondary axis
        ax2 = ax1.twinx()
        assert (
            x == list(eval_average_expected_utilities_over_time.keys())
        ).all(), "Keys should match."
        ax2.plot(
            x,
            list(eval_average_expected_utilities_over_time.values()),
            color="red",
            marker="o",
            linestyle="--",
            label=f"Predicted Utility [{mean(list(eval_average_expected_utilities_over_time.values())):.3f}]",
        )
        ax2.plot(
            x,
            list(self.optimal_average_utilities_over_time.values()),
            color="blue",
            marker="x",
            linestyle="-",
            label=f"Optimal Utility [{mean(list(self.optimal_average_utilities_over_time.values())):.3f}]",
        )
        ax2.plot(
            x,
            list(eval_average_actual_utilities_over_time.values()),
            color="cyan",
            marker="s",
            linestyle="-.",
            label=f"Actual Utility [{mean(list(eval_average_actual_utilities_over_time.values())):.3f}]",
        )
        ax2.set_ylabel("Average Utility")
        ax2.legend(loc="upper right")

        plt.tight_layout()

        # Force the figure to render
        fig.canvas.draw()
        # Close the figure to avoid displaying it during function execution
        plt.close(fig)

        metadata = {
            "mean_predicted_utility": mean(
                list(eval_average_expected_utilities_over_time.values())
            ),
            "mean_optimal_utility": mean(
                list(self.optimal_average_utilities_over_time.values())
            ),
            "mean_actual_utility": mean(
                list(eval_average_actual_utilities_over_time.values())
            ),
            "utilities_over_time": {
                "predicted": eval_average_expected_utilities_over_time,
                "optimal": self.optimal_average_utilities_over_time,
                "actual": eval_average_actual_utilities_over_time,
            },
            "eval_allocations_over_time": eval_allocations_over_time,
            "true_allocations_over_time": self.true_allocations_over_time,
        }

        return fig, metadata

    def visualize_true_curves(self, timestamp=None):
        """
        Visualize the true utility curves for the entire scenario.
        """
        # akrentsel: this will throw an error if timestmap is None. as I'm filtering out None now when generated...
        aucs = self.true_utility_curves[timestamp]
        utility_curves_dict = {}
        for camera, curve in aucs.items():
            utility_curves_dict[camera] = curve.get(self.t_RTT, self.t_SLO).visualize()

        display_plots_in_grid(utility_curves_dict.values())

    def visualize_compare_curves(
        self, window_start_idx, eval_utility_policy, t_RTT=20, t_SLO=150
    ):
        """
        Visualize both true and eval utility curves for a particular widnow_start_idx.
        """

        def visualize_curve_dict(curve_dict):
            grapghs = []
            for camera, curve in curve_dict.items():
                graphs.append(curve.get(t_RTT=t_RTT, t_SLO=t_SLO).visualize())
            return graphs

        example_true_utility_curve_dict = self.true_utility_curves[window_start_idx]
        example_eval_utility_curve_dict = eval_utility_policy.generate_utility_curve(
            self.df, self.scenario_id, window_start_idx=window_start_idx
        )

        graphs = []
        graphs.extend(visualize_curve_dict(example_true_utility_curve_dict))
        num_cols = len(graphs)
        graphs.extend(visualize_curve_dict(example_eval_utility_curve_dict))

        display_plots_in_grid(
            graphs,
            grid_shape=(2, num_cols),
            title=f"Top: True Utility Curves, Bottom: Eval ({str(eval_utility_policy)}) Utility Curves",
        )

    def get_frame(self, window_start_idx, allocator, eval_utility_policy):
        """
        Get a Frame object for a particular window_start_idx.
        """
        eval_utility_curves = eval_utility_policy.generate_utility_curve(
            self.df, self.scenario_id, window_start_idx=window_start_idx
        )
        frame = Frame(
            self.scenario_id,
            window_start_idx,
            self.true_utility_curves[window_start_idx],
            eval_utility_curves,
            allocator,
        )
        return frame

    def eval_sweep_frame_bw(
        self,
        window_start_idx,
        allocator,
        eval_utility_policy,
        smooth_order=False,
        show_model_index=False,
        bandwidth_range=None,
    ):
        """
        Evaluate the utility curves over a range of bandwidths for a single frame.
        """

        if bandwidth_range == None:
            bandwidth_range = range(0, self.bandwidth + 1)
        frame = self.get_frame(window_start_idx, allocator, eval_utility_policy)
        return frame.eval_range(
            t_RTT=self.t_RTT,
            t_SLO=self.t_SLO,
            bandwidth_range=bandwidth_range,
            show_model_index=show_model_index,
            smooth_order=smooth_order,
        )
