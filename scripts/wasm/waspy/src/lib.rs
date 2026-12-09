#![cfg(target_arch = "wasm32")]

use prost::Message;
use prost_wkt_types::Duration;
use temporalio_protos::{
    coresdk::{
        activity_result::activity_resolution,
        workflow_activation::{WorkflowActivation, workflow_activation_job::Variant as Job},
        workflow_commands::{
            CompleteWorkflowExecution, ScheduleActivity, StartTimer, WorkflowCommand,
            workflow_command::Variant as Command,
        },
        workflow_completion::{
            Success, WorkflowActivationCompletion, workflow_activation_completion::Status,
        },
    },
    temporal::api::common::v1::Payload,
};

wit_bindgen::generate!({
    path: "../../../temporalio/bridge/sdk-core/crates/workflow-wasm/wit",
    world: "activation-workflow-module",
});

use exports::temporal::workflow_activation::guest::{
    Guest, GuestWorkflowInstance, LocalActivities, WorkflowInstance,
};

#[link(wasm_import_module = "waspy")]
unsafe extern "C" {
    // Waspy's raw ABI represents both Python int and None with i32 results.
    fn initialize(rounds: i32) -> i32;
    fn signal(value: i32) -> i32;
    fn timer_fired() -> i32;
    fn activity_resolved(value: i32) -> i32;
    fn next_command() -> i32;
    fn command_value() -> i32;
}

struct Adapter;

struct Instance {
    task_queue: String,
    disable_eager_activity_execution: bool,
    timer_seq: std::cell::Cell<u32>,
    activity_seq: std::cell::Cell<u32>,
}

impl Guest for Adapter {
    type WorkflowInstance = Instance;

    fn list_workflows() -> Result<Vec<String>, String> {
        Ok(vec!["WaspyRoundTrip".into()])
    }

    fn instantiate_workflow(
        _namespace: String,
        task_queue: String,
        _enabled_logic_flags: Vec<u32>,
        _local_activity_registry: Option<LocalActivities>,
        disable_eager_activity_execution: bool,
    ) -> Result<WorkflowInstance, String> {
        // Core creates a fresh component store per run, so Waspy's globals
        // belong to this workflow instance.
        Ok(WorkflowInstance::new(Instance {
            task_queue,
            disable_eager_activity_execution,
            timer_seq: 0.into(),
            activity_seq: 0.into(),
        }))
    }
}

fn decode_int(payload: Option<&Payload>) -> Result<i32, String> {
    let payload = payload.ok_or("expected an integer payload")?;
    if payload.metadata.get("encoding").map(Vec::as_slice) != Some(b"json/plain") {
        return Err("expected json/plain encoding".into());
    }
    serde_json::from_slice(&payload.data).map_err(|error| error.to_string())
}

fn encode_int(value: i32) -> Payload {
    Payload {
        metadata: [("encoding".into(), b"json/plain".to_vec())].into(),
        data: value.to_string().into_bytes(),
        ..Default::default()
    }
}

impl GuestWorkflowInstance for Instance {
    fn activate(&self, input: Vec<u8>) -> Result<Vec<u8>, String> {
        let activation =
            WorkflowActivation::decode(input.as_slice()).map_err(|error| error.to_string())?;
        for job in activation.jobs {
            match job.variant.ok_or("missing activation job")? {
                Job::InitializeWorkflow(init) => {
                    let rounds = decode_int(init.arguments.first())?;
                    if init.workflow_type != "WaspyRoundTrip" || rounds <= 0 {
                        return Err("expected WaspyRoundTrip with a positive round count".into());
                    }
                    unsafe { initialize(rounds) };
                }
                Job::SignalWorkflow(job) if job.signal_name == "advance" => {
                    let value = decode_int(job.input.first())?;
                    unsafe { signal(value) };
                }
                Job::FireTimer(job) if job.seq == self.timer_seq.get() => {
                    unsafe { timer_fired() };
                }
                Job::ResolveActivity(job) if job.seq == self.activity_seq.get() => {
                    let Some(activity_resolution::Status::Completed(result)) =
                        job.result.and_then(|result| result.status)
                    else {
                        return Err("the spike supports successful activities only".into());
                    };
                    let value = decode_int(result.result.as_ref())?;
                    unsafe { activity_resolved(value) };
                }
                Job::RemoveFromCache(_) => return Ok(completion(activation.run_id, None)),
                _ => return Err("unsupported activation for WaspyRoundTrip".into()),
            }
        }
        let command = match unsafe { next_command() } {
            0 => None,
            1 => {
                let seq = self.timer_seq.get() + 1;
                self.timer_seq.set(seq);
                Some(Command::StartTimer(StartTimer {
                    seq,
                    start_to_fire_timeout: Some(Duration {
                        seconds: 0,
                        nanos: 1_000_000,
                    }),
                }))
            }
            2 => {
                let seq = self.activity_seq.get() + 1;
                self.activity_seq.set(seq);
                Some(Command::ScheduleActivity(ScheduleActivity {
                    seq,
                    activity_id: seq.to_string(),
                    activity_type: "waspy_echo".into(),
                    task_queue: self.task_queue.clone(),
                    arguments: vec![encode_int(unsafe { command_value() })],
                    start_to_close_timeout: Some(Duration {
                        seconds: 5,
                        nanos: 0,
                    }),
                    do_not_eagerly_execute: self.disable_eager_activity_execution,
                    ..Default::default()
                }))
            }
            3 => Some(Command::CompleteWorkflowExecution(
                CompleteWorkflowExecution {
                    result: Some(encode_int(unsafe { command_value() })),
                },
            )),
            _ => return Err("unknown Waspy command".into()),
        };
        Ok(completion(activation.run_id, command))
    }
}

fn completion(run_id: String, command: Option<Command>) -> Vec<u8> {
    WorkflowActivationCompletion {
        run_id,
        status: Some(Status::Successful(Success {
            commands: command
                .into_iter()
                .map(|variant| WorkflowCommand {
                    variant: Some(variant),
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })),
        ..Default::default()
    }
    .encode_to_vec()
}

export!(Adapter);
