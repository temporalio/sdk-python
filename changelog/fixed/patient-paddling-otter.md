`WorkflowStreamClient.flush()` now returns once the items buffered when it was called are delivered, instead of not returning while another task keeps publishing to the same client.
