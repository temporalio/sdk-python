Every Stream call, including create, read and describe, now goes through its experimental interceptor hook, and the client hooks of those three take the request and return the response.
