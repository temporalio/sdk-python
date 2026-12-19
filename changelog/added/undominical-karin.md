Core: Core supports per-call opt-in to Local Execution for timers and regular Activities when the server offers it, including handing off unfinished work when the Workflow Task checkpoints.
Core: Core supports worker-level opt-in to Activity CompletionWithStart. Eligible Activity successes can advance a cached Workflow and commit its commands in the same request.
