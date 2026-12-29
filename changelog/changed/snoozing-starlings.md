The SDK now imports `grpcio` only when you access the generated gRPC bindings. Importing those bindings can still enable the GIL.
