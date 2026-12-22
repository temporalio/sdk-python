Send an `ApplicationError` raised with `next_retry_delay=timedelta(0)` to the server with its zero delay, so the activity is retried right away instead of after the retry policy's backoff.
