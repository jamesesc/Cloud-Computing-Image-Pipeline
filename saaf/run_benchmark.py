import argparse
import boto3
import concurrent.futures
import csv
import json
import statistics
import time
import uuid
from PIL import Image
from io import BytesIO
from pathlib import PurePosixPath
from pathlib import Path
from datetime import datetime, timezone
from botocore.config import Config
from datetime import datetime, timedelta, timezone
import os 
from dotenv import load_dotenv
# ==================================================
# CONFIGURATION
# ==================================================
load_dotenv()
ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "saaf" / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

REGION = os.getenv("REGION")
BUCKET = os.getenv("BUCKET")
INPUT_PREFIX = os.getenv("INPUT_PREFIX")

DATASET_SIZE = 1000
STAGES = 5

CONCURRENCY_LEVELS = [1, 10, 25, 50, 100]


# Match this to the memory configured in Terraform.
MEMORY_MB = 3008

POLL_INTERVAL = 2

session = boto3.Session(region_name=REGION)

s3 = session.client(
    "s3",
    config=Config(
        connect_timeout=10,
        read_timeout=30,
        retries={"max_attempts": 3, "mode": "standard"}
    )
)

sfn = session.client(
    "stepfunctions",
    config=Config(
        connect_timeout=10,
        read_timeout=30,
        retries={"max_attempts": 3, "mode": "standard"}
    )
)

cloudwatch = session.client("cloudwatch")


# ==================================================
# STEP FUNCTIONS DISCOVERY
# ==================================================

def discover_state_machines():

    expected_names = {
        "claude": "claude-image-processing-pipeline",
        "gemini": "gemini-image-processing-pipeline"
    }

    found = {}

    paginator = sfn.get_paginator("list_state_machines")

    for page in paginator.paginate():
        for machine in page.get("stateMachines", []):
            for model, expected_name in expected_names.items():
                if machine.get("name") == expected_name:
                    found[model] = machine["stateMachineArn"]

    missing = [
        name for model, name in expected_names.items()
        if model not in found
    ]

    if missing:
        raise RuntimeError(
            f"Could not find Step Functions: {', '.join(missing)}"
        )

    return found


CONFIG = {
    "bucket": BUCKET,
    "state_machines": {},
    "baseline_concurrency": 100,
    "cold_runs": 10,
    "cold_idle_seconds": 300
}


# ==================================================
# GET BMP DATASET FROM S3
# ==================================================

def get_dataset_from_s3(bucket):

    paginator = s3.get_paginator("list_objects_v2")

    images = []

    for page in paginator.paginate(
        Bucket=bucket,
        Prefix=INPUT_PREFIX
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]

            if key.lower().endswith(".bmp"):

                image_name = key[len(INPUT_PREFIX):]

                if image_name and "/" not in image_name:
                    images.append(image_name)

    images.sort()

    print(
        f"\nFound {len(images)} BMP images "
        f"in s3://{bucket}/{INPUT_PREFIX}"
    )

    if len(images) < DATASET_SIZE:
        raise RuntimeError(
            f"Expected at least {DATASET_SIZE} BMP images, "
            f"but found {len(images)}."
        )

    images = images[:DATASET_SIZE]

    print(f"Testing only {len(images)} images.")

    return images

def convert_s3_jpegs_to_bmp():
    paginator = s3.get_paginator("list_objects_v2")

    converted = 0
    failed = 0

    for page in paginator.paginate(Bucket=BUCKET, Prefix="input/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]

            if not key.lower().endswith((".jpg", ".jpeg")):
                continue

            bmp_key = str(PurePosixPath(key).with_suffix(".bmp"))

            print(f"Starting conversion: {key}", flush=True)

            try:
                response = s3.get_object(Bucket=BUCKET, Key=key)

                with Image.open(BytesIO(response["Body"].read())) as image:
                    output = BytesIO()
                    image.convert("RGB").save(output, format="BMP")
                    output.seek(0)

                s3.upload_fileobj(
                    output,
                    BUCKET,
                    bmp_key,
                    ExtraArgs={"ContentType": "image/bmp"}
                )

                converted += 1
                print(
                    f"Uploaded: {bmp_key} | "
                    f"Progress: {converted} converted, {failed} failed",
                    flush=True
                )

            except Exception as e:
                failed += 1
                print(f"FAILED: {key}: {e}", flush=True)

    print(f"\nBMP conversion complete: {converted} successful, {failed} failed")
# ==================================================
# STATISTICS
# ==================================================

def calculate_statistics(values):

    if not values:
        return {
            "average": 0,
            "std_dev": 0,
            "cv_percent": 0
        }

    average = statistics.mean(values)

    std = (
        statistics.stdev(values)
        if len(values) > 1 else 0
    )

    cv = std / average * 100 if average else 0

    return {
        "average": round(average, 4),
        "std_dev": round(std, 4),
        "cv_percent": round(cv, 2)
    }


def save_csv(filename, rows):

    if not rows:
        return

    path = RESULTS / filename

    with open(path, "w", newline="") as f:

        writer = csv.DictWriter(
            f,
            fieldnames=rows[0].keys()
        )

        writer.writeheader()
        writer.writerows(rows)

    print(f"Saved {path}")


# ==================================================
# STEP FUNCTIONS
# ==================================================

def start_workflow(model, state_machine_arn,
                   bucket, image_name):

    payload = json.dumps({
        "bucket": bucket,
        "image_name": image_name
    })

    execution_name = f"{model}-{uuid.uuid4().hex[:20]}"

    response = sfn.start_execution(
        stateMachineArn=state_machine_arn,
        name=execution_name,
        input=payload
    )

    return response["executionArn"]


def wait_for_workflow(execution_arn):

    while True:

        response = sfn.describe_execution(
            executionArn=execution_arn
        )

        status = response["status"]

        if status == "SUCCEEDED":

            output = response.get("output", "{}")

            return {
                "status": status,
                "output": json.loads(output),
                "error": None
            }

        if status in ["FAILED", "TIMED_OUT", "ABORTED"]:

            return {
                "status": status,
                "output": {},
                "error": response.get("cause", "Unknown error")
            }

        time.sleep(POLL_INTERVAL)


# ==================================================
# VERIFY OUTPUT
# ==================================================

def verify_output(bucket, model, image_name):

    image_stem = Path(image_name).stem

    output_key = (
        f"{model}/stage5/{image_stem}.rle"
    )

    try:

        response = s3.head_object(
            Bucket=bucket,
            Key=output_key
        )

        return {
            "exists": True,
            "size_bytes": response["ContentLength"],
            "output_key": output_key
        }

    except s3.exceptions.ClientError:

        return {
            "exists": False,
            "size_bytes": 0,
            "output_key": output_key
        }


# ==================================================
# PROCESS ONE IMAGE
# ==================================================

def get_stage_durations(execution_arn):

    history = []
    next_token = None

    while True:
        if next_token:
            response = sfn.get_execution_history(
                executionArn=execution_arn,
                nextToken=next_token,
                includeExecutionData=False
            )
        else:
            response = sfn.get_execution_history(
                executionArn=execution_arn,
                includeExecutionData=False
            )

        history.extend(response["events"])

        next_token = response.get("nextToken")
        if not next_token:
            break

    stage_starts = {}
    stage_durations = {}

    for event in history:

        event_type = event["type"]
        timestamp = event["timestamp"]

        if event_type == "TaskStateEntered":
            stage = event["stateEnteredEventDetails"]["name"]
            stage_starts[stage] = timestamp

        elif event_type == "TaskStateExited":
            stage = event["stateExitedEventDetails"]["name"]

            if stage in stage_starts:
                duration = (
                    timestamp - stage_starts[stage]
                ).total_seconds()

                stage_durations[stage.lower()] = duration

    return stage_durations

def get_stage_outputs(execution_arn):
    """Return each Step Functions task state's output.

    If the Lambda response includes the SAAF Inspector.finish() result and
    the state machine preserves that response, it will be captured here.
    """
    history = []
    next_token = None

    while True:
        request = {
            "executionArn": execution_arn,
            "includeExecutionData": True
        }
        if next_token:
            request["nextToken"] = next_token

        response = sfn.get_execution_history(**request)
        history.extend(response.get("events", []))
        next_token = response.get("nextToken")
        if not next_token:
            break

    stage_outputs = {}

    for event in history:
        if event.get("type") != "TaskStateExited":
            continue

        details = event.get("stateExitedEventDetails", {})
        stage_name = details.get("name", f"task_{event.get('id', 'unknown')}")
        raw_output = details.get("output", "{}")

        try:
            parsed_output = json.loads(raw_output) if isinstance(raw_output, str) else raw_output
        except (TypeError, json.JSONDecodeError):
            parsed_output = {"unparsed_output": raw_output}

        stage_outputs[stage_name] = {
            "output": parsed_output,
            "output_truncated": details.get("outputDetails", {}).get("truncated", False)
        }

    return stage_outputs

def process_image(model, state_machine_arn,
                  bucket, image_name):

    start = time.perf_counter()
    execution_arn = ""

    try:

        execution_arn = start_workflow(
            model,
            state_machine_arn,
            bucket,
            image_name
        )

        result = wait_for_workflow(execution_arn)

        duration = time.perf_counter() - start

        if result["status"] != "SUCCEEDED":

            return {
                "model": model,
                "image": image_name,
                "success": False,
                "duration_seconds": round(duration, 4),
                "execution_arn": execution_arn,
                "stage_durations": {},
                "stage_outputs": {},
                "error": result["error"],
                "output": {}
            }

        verification = verify_output(
            bucket,
            model,
            image_name
        )

        stage_durations = get_stage_durations(execution_arn)
        stage_outputs = get_stage_outputs(execution_arn)

        return {
            "model": model,
            "image": image_name,
            "success": verification["exists"],
            "duration_seconds": round(duration, 4),
            "execution_arn": execution_arn,
            "stage_durations": stage_durations,
            "stage_outputs": stage_outputs,
            "error": None if verification["exists"]
                     else "Final S3 output missing",
            "output": result["output"]
        }

    except Exception as e:

        return {
            "model": model,
            "image": image_name,
            "success": False,
            "duration_seconds": round(
                time.perf_counter() - start, 4
            ),
            "execution_arn": execution_arn,
            "stage_durations": {},
            "stage_outputs": {},
            "error": str(e),
            "output": {}
        }


# ==================================================
# RUN DATASET
# ==================================================

def run_dataset(model, arn, bucket,
                images, concurrency):

    results = []

    start = time.perf_counter()

    print(
        f"\nRunning {model.upper()} "
        f"with concurrency {concurrency}"
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=concurrency
    ) as executor:

        futures = [
            executor.submit(
                process_image,
                model,
                arn,
                bucket,
                image
            )
            for image in images
        ]

        for index, future in enumerate(
            concurrent.futures.as_completed(futures), 1
        ):

            result = future.result()
            results.append(result)

            if index % 25 == 0 or index == len(futures):
                print(f"Completed {index}/{len(futures)}")

    total_time = time.perf_counter() - start

    successful = sum(
        1 for r in results if r["success"]
    )

    throughput = (
        successful / total_time
        if total_time else 0
    )

    print(f"Successful: {successful}/{len(images)}")
    print(f"Total time: {total_time:.2f} seconds")
    print(f"Throughput: {throughput:.4f} images/sec")

    return results, total_time, throughput


# ==================================================
# WORKFLOW BENCHMARK
# ==================================================



def calculate_container_statistics(results):

    container_ids = set()
    new_container_ids = set()
    new_container_count = 0

    for result in results:

        stage_outputs = result.get("stage_outputs", {})

        for stage_data in stage_outputs.values():

            output = stage_data.get("output", {})

            # Find the SAAF metrics for this stage
            for key, metrics in output.items():

                if not isinstance(metrics, dict):
                    continue

                if "containerID" not in metrics:
                    continue

                container_id = metrics.get("containerID")

                if container_id:
                    container_ids.add(container_id)

                if metrics.get("newcontainer") == 1:
                    new_container_count += 1

                    if container_id:
                        new_container_ids.add(container_id)

    return {
        "total_containers": len(container_ids),
        "new_containers": (
            len(new_container_ids)
            if new_container_ids
            else new_container_count
        )
    }


def benchmark_workflows(config, images):

    rows = []
    summaries = []

    bucket = config["bucket"]
    machines = config["state_machines"]

    for model, arn in machines.items():

        model_start = time.perf_counter()

        results, processing_time, throughput = run_dataset(
            model,
            arn,
            bucket,
            images,
            config["baseline_concurrency"]
        )

        total_time = time.perf_counter() - model_start

        successful_results = [
            r for r in results if r["success"]
        ]

        successful = len(successful_results)

        durations = [
            r["duration_seconds"]
            for r in successful_results
        ]

        stats = calculate_statistics(durations)

        container_stats = calculate_container_statistics(
            successful_results
        )

        # ------------------------------------------
        # CALCULATE STAGE TIMES AND OVERHEAD
        # ------------------------------------------

        stage_averages = {}
        total_stage_times = []
        overhead_times = []

        for r in successful_results:

            stage_times = r.get("stage_durations", {})

            total_stage_time = sum(
                stage_times.get(f"stage{i}", 0)
                for i in range(1, 6)
            )

            non_task_overhead = (
                r["duration_seconds"] - total_stage_time
            )

            total_stage_times.append(total_stage_time)
            overhead_times.append(non_task_overhead)

        # Average duration for each stage
        for stage_num in range(1, 6):

            stage_key = f"stage{stage_num}_seconds"

            stage_values = [
                r.get("stage_durations", {}).get(
                    f"stage{stage_num}", 0
                )
                for r in successful_results
            ]

            valid_values = [
                value for value in stage_values
                if value > 0
            ]

            stage_averages[stage_key] = round(
                sum(valid_values) / len(valid_values), 4
            ) if valid_values else 0

        average_stage_task_time = (
            statistics.mean(total_stage_times)
            if total_stage_times else 0
        )

        average_non_task_overhead = (
            statistics.mean(overhead_times)
            if overhead_times else 0
        )

        # ------------------------------------------
        # WORKFLOW SUMMARY
        # ------------------------------------------

        summaries.append({

            "model": model,
            "images": len(images),
            "successful": successful,

            "total_containers": container_stats["total_containers"],
            "new_containers": container_stats["new_containers"],

            "workflow_seconds": round(total_time, 4),

            "throughput_images_per_second": round(
                successful / total_time if total_time else 0,
                4
            ),

            "average_image_latency": stats["average"],
            "std_dev": stats["std_dev"],
            "cv_percent": stats["cv_percent"],

            "average_stage_task_seconds": round(
                average_stage_task_time, 4
            ),

            "average_non_task_overhead_seconds": round(
                average_non_task_overhead, 4
            ),

            **stage_averages
        })

        # ------------------------------------------
        # INDIVIDUAL IMAGE RESULTS
        # ------------------------------------------

        for r in results:

            stage_times = r.get("stage_durations", {})

            total_stage_time = sum(
                stage_times.get(f"stage{i}", 0)
                for i in range(1, 6)
            )

            non_task_overhead = (
                r["duration_seconds"] - total_stage_time
            )

            rows.append({

                "model": model,
                "image": r["image"],
                "success": r["success"],
                "duration_seconds": r["duration_seconds"],

                "stage1_seconds": stage_times.get("stage1", 0),
                "stage2_seconds": stage_times.get("stage2", 0),
                "stage3_seconds": stage_times.get("stage3", 0),
                "stage4_seconds": stage_times.get("stage4", 0),
                "stage5_seconds": stage_times.get("stage5", 0),

                "total_stage_task_seconds": round(
                    total_stage_time, 4
                ),

                "non_task_overhead_seconds": round(
                    non_task_overhead, 4
                ),

                "stage_outputs_json": json.dumps(
                    r.get("stage_outputs", {}), default=str
                ),

                "execution_arn": r["execution_arn"],
                "error": r["error"]
            })

    save_csv("workflow_results.csv", rows)
    save_csv("workflow_summary.csv", summaries)



# ==================================================
# COLD / WARM TESTS
# ==================================================

def benchmark_cold_warm(config, images):

    rows = []

    bucket = config["bucket"]
    machines = config["state_machines"]

    cold_runs = config["cold_runs"]
    idle_seconds = config["cold_idle_seconds"]

    image = images[0]

    def run_model(model, arn):

        model_rows = []

        print(
            f"\nStarting cold/warm benchmark for {model.upper()}",
            flush=True
        )

        for run in range(1, cold_runs + 1):

            # ------------------------------------------
            # WAIT BEFORE COLD TEST
            # ------------------------------------------

            print(
                f"\n{model}: waiting {idle_seconds}s "
                f"before cold test {run}/{cold_runs}",
                flush=True
            )

            time.sleep(idle_seconds)

            # ------------------------------------------
            # COLD TEST
            # ------------------------------------------

            print(
                f"{model}: running COLD test {run}/{cold_runs}",
                flush=True
            )

            cold_result = process_image(
                model, arn, bucket, image
            )

            model_rows.append({
                "model": model,
                "type": "cold",
                "run": run,
                "idle_seconds": idle_seconds,
                "duration_seconds": cold_result["duration_seconds"],
                "success": cold_result["success"],
                "error": cold_result.get("error", "")
            })

            print(
                f"{model}: COLD {run} completed in "
                f"{cold_result['duration_seconds']:.4f}s",
                flush=True
            )

            # ------------------------------------------
            # WARM TEST IMMEDIATELY AFTER COLD
            # ------------------------------------------

            print(
                f"{model}: running WARM test {run}/{cold_runs}",
                flush=True
            )

            warm_result = process_image(
                model, arn, bucket, image
            )

            model_rows.append({
                "model": model,
                "type": "warm",
                "run": run,
                "idle_seconds": 0,
                "duration_seconds": warm_result["duration_seconds"],
                "success": warm_result["success"],
                "error": warm_result.get("error", "")
            })

            print(
                f"{model}: WARM {run} completed in "
                f"{warm_result['duration_seconds']:.4f}s",
                flush=True
            )

        return model_rows

    # ------------------------------------------
    # RUN CLAUDE AND GEMINI CONCURRENTLY
    # ------------------------------------------

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(machines)
    ) as executor:

        futures = {
            executor.submit(run_model, model, arn): model
            for model, arn in machines.items()
        }

        for future in concurrent.futures.as_completed(futures):

            model = futures[future]

            try:
                rows.extend(future.result())

                print(
                    f"\n{model.upper()} cold/warm benchmark finished.",
                    flush=True
                )

            except Exception as e:
                print(
                    f"\nERROR in {model.upper()} benchmark: {e}",
                    flush=True
                )

    # ------------------------------------------
    # SAVE RESULTS
    # ------------------------------------------

    rows.sort(
        key=lambda r: (
            r["run"],
            0 if r["type"] == "cold" else 1,
            r["model"]
        )
    )

    save_csv("cold_warm_results.csv", rows)

    print("\nCold/warm benchmark completed.", flush=True)


# ==================================================
# CONCURRENCY TESTS
# ==================================================

def benchmark_concurrency(config, images):

    rows = []
    image_rows = []

    bucket = config["bucket"]
    machines = config["state_machines"]

    for model, arn in machines.items():

        for concurrency in CONCURRENCY_LEVELS:

            selected_images = images[:concurrency]

            results, total_time, throughput = run_dataset(
                model,
                arn,
                bucket,
                selected_images,
                concurrency
            )

            successful = sum(
                1 for r in results if r["success"]
            )

            durations = [
                r["duration_seconds"]
                for r in results if r["success"]
            ]

            stats = calculate_statistics(durations)

            for result in results:
                image_rows.append({
                    "model": model,
                    "concurrency": concurrency,
                    "image": result.get("image"),
                    "success": result.get("success"),
                    "duration_seconds": result.get("duration_seconds"),
                    "stage_outputs_json": json.dumps(
                        result.get("stage_outputs", {}), default=str
                    ),
                    "execution_arn": result.get("execution_arn"),
                    "error": result.get("error")
                })

            rows.append({
                "model": model,
                "concurrency": concurrency,
                "successful": successful,
                "total_time_seconds": round(total_time, 4),
                "throughput": round(throughput, 4),
                **stats
            })

    save_csv("concurrency_results.csv", rows)
    save_csv("concurrency_image_results.csv", image_rows)



# ==================================================
# MAIN
# ==================================================

def main():
    
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--skip-cold",
        action="store_true"
    )

    parser.add_argument(
        "--skip-concurrency",
        action="store_true"
    )

    parser.add_argument(
        "--skip-cost",
        action="store_true"
    )

    args = parser.parse_args()

    print("=" * 55, flush=True)
    print("TCSS-462 REAL AWS BENCHMARK STARTING", flush=True)
    print(f"Script: {Path(__file__).resolve()}", flush=True)
    print(f"Project root: {ROOT}", flush=True)
    print(f"AWS region: {REGION}", flush=True)
    print(f"S3 bucket: {BUCKET}", flush=True)

    print("\nChecking AWS credentials and Step Functions...")

    config = CONFIG.copy()
    config["state_machines"] = discover_state_machines()

    for model, arn in config["state_machines"].items():
        print(f"  {model}: {arn}")

    print("\nReading BMP images directly from S3...")

    images = get_dataset_from_s3(BUCKET)

    start_time = datetime.now(timezone.utc)

    print("=" * 55)
    print("TCSS-462 REAL AWS BENCHMARK")
    print("=" * 55)

    print("Bucket:", BUCKET)
    print("Input folder:", INPUT_PREFIX)
    print("Dataset:", len(images))
    print("Format: BMP")
    print("Region:", REGION)

    print("\nStarting workflow benchmark...")

    #benchmark_workflows(config, images)

    print("\nWorkflow benchmark finished.")

    
    benchmark_cold_warm(config, images)

  
    benchmark_concurrency(config, images)

    print("\nREAL AWS BENCHMARK COMPLETE")
    print("Results:", RESULTS)


if __name__ == "__main__":
    main()