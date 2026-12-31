With `plugin_shutdown_timeout=timedelta(0)`, exiting `async with Worker(...)` now requests cancellation of unfinished plugin cleanup immediately after shutdown.
