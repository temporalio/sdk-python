Every Stream call, including create, read and describe, now goes through its experimental interceptor hook. The client hooks of create and describe take the request and return the response.
