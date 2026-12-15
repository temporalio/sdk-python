//go:build integration

package e2e

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"os/exec"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/stretchr/testify/require"
	commonpb "go.temporal.io/api/common/v1"
	nexuspb "go.temporal.io/api/nexus/v1"
	"go.temporal.io/api/operatorservice/v1"
	"go.temporal.io/api/workflowservice/v1"
	"go.temporal.io/sdk/client"
	"go.temporal.io/sdk/converter"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/types/known/durationpb"

	"go.temporal.io/proxy/internal/config"
	"go.temporal.io/proxy/internal/dataplane/dataplanetest"
)

func TestPythonNexusHTTPMountAcrossNamespaces(t *testing.T) {
	addr := os.Getenv("NEXUS_CONTEXT_SERVER")
	if addr == "" {
		t.Skip("NEXUS_CONTEXT_SERVER must point at a local Temporal Server")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Minute)
	defer cancel()

	suffix := uuid.NewString()[:8]
	callerNS, handlerNS := "http-caller-"+suffix, "http-handler-"+suffix
	const queue = "http-nexus-handler"
	const serviceName = "http-nexus-service"
	const token = "local-test-token"

	direct, err := client.DialContext(ctx, client.Options{HostPort: addr, Namespace: callerNS})
	require.NoError(t, err)
	t.Cleanup(direct.Close)
	for _, ns := range []string{callerNS, handlerNS} {
		_, err := direct.WorkflowService().RegisterNamespace(ctx, &workflowservice.RegisterNamespaceRequest{
			Namespace: ns, WorkflowExecutionRetentionPeriod: durationpb.New(24 * time.Hour),
		})
		require.NoError(t, err)
	}
	callerPolicy := config.KeyPolicy{URI: testingKeyURIOf(t, 42), Duration: time.Hour}
	handlerPolicy := config.KeyPolicy{URI: testingKeyURIOf(t, 43), Duration: time.Hour}
	endpoints := []struct {
		name   string
		policy config.KeyPolicy
	}{
		{"http-blue-" + suffix, config.KeyPolicy{URI: testingKeyURIOf(t, 55), Duration: time.Hour}},
		{"http-green-" + suffix, config.KeyPolicy{URI: testingKeyURIOf(t, 66), Duration: time.Hour}},
	}
	keys := make(map[string]config.KeyPolicy, len(endpoints))
	for _, endpoint := range endpoints {
		_, err := direct.OperatorService().CreateNexusEndpoint(ctx, &operatorservice.CreateNexusEndpointRequest{
			Spec: &nexuspb.EndpointSpec{
				Name: endpoint.name,
				Target: &nexuspb.EndpointTarget{Variant: &nexuspb.EndpointTarget_Worker_{
					Worker: &nexuspb.EndpointTarget_Worker{Namespace: handlerNS, TaskQueue: queue},
				}},
			},
		})
		require.NoError(t, err)
		keys[endpoint.name] = endpoint.policy
	}

	makeConfig := func(authToken string) *config.Config {
		return &config.Config{
			Listen:    config.ListenConfig{HostPort: "127.0.0.1:0", Insecure: true},
			Routing:   config.Routing{DefaultUpstream: "local"},
			Upstreams: config.UpstreamList{{Name: "local", Listen: config.ListenConfig{HostPort: addr, Insecure: true}}},
			HTTP: config.HTTP{StandaloneNexus: config.StandaloneNexus{
				Listen: config.ListenConfig{HostPort: "127.0.0.1:0", Insecure: true},
				Connectors: []config.NexusConnector{{
					Name: "caller", PathPrefix: "/caller", Namespace: callerNS, Identity: "http-mount-test",
					Auth: &config.AuthConfig{StaticToken: &config.StaticTokenConfig{Token: authToken}},
				}},
			}},
			Encryption: config.Encryption{
				Enabled: true, Failures: true, NamespaceBinding: config.NamespaceBindingStrict,
				Default: &callerPolicy, Overrides: map[string]config.KeyPolicy{handlerNS: handlerPolicy},
				NexusEndpoints: keys,
			},
		}
	}
	producerProxy := dataplanetest.Start(t, makeConfig(token))
	readerProxy := dataplanetest.Start(t, makeConfig(token))
	require.NotEmpty(t, producerProxy.NexusHTTPAddr())
	require.NotEqual(t, producerProxy.Addr(), producerProxy.NexusHTTPAddr())
	require.NotEqual(t, producerProxy.NexusHTTPAddr(), readerProxy.NexusHTTPAddr())

	handler, err := client.DialContext(ctx, client.Options{HostPort: producerProxy.Addr(), Namespace: handlerNS})
	require.NoError(t, err)
	t.Cleanup(handler.Close)

	python := os.Getenv("NEXUS_PYTHON_BIN")
	worker := os.Getenv("NEXUS_PYTHON_WORKER")
	require.NotEmpty(t, python)
	require.NotEmpty(t, worker)
	t.Run("worker-callbacks", func(t *testing.T) {
		harness := os.Getenv("NEXUS_PYTHON_CALLBACK")
		require.NotEmpty(t, harness)
		process := exec.CommandContext(ctx, python, harness, readerProxy.Addr(), producerProxy.Addr(),
			callerNS, handlerNS, queue, endpoints[0].name, endpoints[1].name)
		output, err := process.CombinedOutput()
		t.Logf("%s", output)
		require.NoError(t, err)
	})
	process := exec.CommandContext(ctx, python, worker, producerProxy.Addr(), handlerNS, queue)
	process.Stdout = os.Stdout
	process.Stderr = os.Stderr
	require.NoError(t, process.Start())
	t.Cleanup(func() { _ = process.Process.Kill(); _ = process.Wait() })

	httpClient := &http.Client{Timeout: 30 * time.Second}
	t.Cleanup(httpClient.CloseIdleConnections)
	call := func(t *testing.T, method, path string, body any, bearer string, wantStatus int) []byte {
		t.Helper()
		var data []byte
		var err error
		if body != nil {
			data, err = json.Marshal(body)
			require.NoError(t, err)
		}
		address := readerProxy.NexusHTTPAddr()
		if method == http.MethodPost {
			address = producerProxy.NexusHTTPAddr()
		}
		request, err := http.NewRequestWithContext(ctx, method, "http://"+address+"/caller"+path, bytes.NewReader(data))
		require.NoError(t, err)
		if bearer != "" {
			request.Header.Set("Authorization", "Bearer "+bearer)
		}
		response, err := httpClient.Do(request)
		require.NoError(t, err)
		defer response.Body.Close()
		data, err = io.ReadAll(response.Body)
		require.NoError(t, err)
		require.Equal(t, wantStatus, response.StatusCode, "%s %s: %s", method, path, data)
		return data
	}

	for _, endpoint := range endpoints {
		for _, operation := range []string{"echo", "workflow", "update", "activity", "update-rejected"} {
			for _, fail := range []bool{false, true} {
				rejected := operation == "update-rejected"
				if rejected && !fail {
					continue
				}
				invokedOperation := operation
				if rejected {
					invokedOperation = "update"
				}
				label := "success"
				if fail {
					label = "failure"
				}
				t.Run(endpoint.name+"/"+operation+"/"+label, func(t *testing.T) {
					id := uuid.NewString()
					if invokedOperation == "update" {
						_, err := handler.ExecuteWorkflow(ctx, client.StartWorkflowOptions{ID: id, TaskQueue: queue}, "UpdateWorkflow")
						require.NoError(t, err)
					}
					path := "/operations/" + id
					body := map[string]any{
						"endpoint": endpoint.name, "service": serviceName, "operation": invokedOperation,
						"input": map[string]any{"value": id, "fail": fail, "reject": rejected}, "scheduleToCloseTimeout": "35s",
					}
					start := new(workflowservice.StartNexusOperationExecutionResponse)
					require.NoError(t, protojson.Unmarshal(call(t, http.MethodPost, path, body, token, http.StatusCreated), start))
					query := "?noPayloadShorthand&runId=" + start.GetRunId()
					if fail {
						result := call(t, http.MethodGet, path+"/poll"+query, nil, token, http.StatusFailedDependency)
						assertHTTPNexusFailureDetail(t, result, id)
					} else {
						polled := new(workflowservice.PollNexusOperationExecutionResponse)
						require.NoError(t, protojson.Unmarshal(call(t, http.MethodGet, path+"/poll"+query, nil, token, http.StatusOK), polled))
						var value string
						require.NoError(t, converter.GetDefaultDataConverter().FromPayload(polled.GetResult(), &value))
						require.Equal(t, id, value)
						require.Equal(t, endpoint.name, polled.GetPropagatedNexusSerializationContext().GetEndpoint())
					}
					raw, err := direct.WorkflowService().DescribeNexusOperationExecution(ctx, &workflowservice.DescribeNexusOperationExecutionRequest{
						Namespace: callerNS, OperationId: id, RunId: start.GetRunId(), IncludeInput: true, IncludeOutcome: true,
					})
					require.NoError(t, err)
					requireSealedBy(t, raw.GetInput(), callerNS, endpoint.policy)
					if fail {
						var encoded *commonpb.Payload
						for failure := raw.GetFailure(); failure != nil && encoded == nil; failure = failure.GetCause() {
							encoded = failure.GetEncodedAttributes()
						}
						requireSealedBy(t, encoded, handlerNS, endpoint.policy)
					} else {
						requireSealedBy(t, raw.GetResult(), handlerNS, endpoint.policy)
					}
					if operation == "workflow" {
						history, err := direct.WorkflowService().GetWorkflowExecutionHistory(ctx, &workflowservice.GetWorkflowExecutionHistoryRequest{
							Namespace: handlerNS, Execution: &commonpb.WorkflowExecution{WorkflowId: id},
						})
						require.NoError(t, err)
						attrs := history.GetHistory().GetEvents()[0].GetWorkflowExecutionStartedEventAttributes()
						require.Equal(t, endpoint.name, attrs.GetPropagatedNexusSerializationContext().GetEndpoint())
						requireSealedBy(t, attrs.GetInput().GetPayloads()[0], handlerNS, handlerPolicy)
					}
				})
			}
		}
	}
}
