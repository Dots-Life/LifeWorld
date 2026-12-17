import pytest

from lifeworld.apps.kernel_protocol import (
    AppPeerGrant,
    AppPermissionProfile,
    AppRequestBroker,
    AppResponse,
    CapabilityDenied,
    KernelCapabilityGrant,
    KernelPort,
    KernelResult,
)


class RecordingKernel:
    def __init__(self):
        self.queries = []
        self.batches = []

    def query(self, request, grant):
        self.queries.append((request, grant))
        return KernelResult(
            ok=True,
            result={"condition": "rain", "source": "kernel"},
            request_id=request.request_id,
            kernel_revision=7,
        )

    def apply(self, request, grants):
        self.batches.append((request, grants))
        return KernelResult(
            ok=True,
            result={"payment_id": "PAY-1", "status": "completed"},
            request_id=request.request_id,
            changed_refs=("payment:PAY-1",),
            kernel_revision=8,
        )


def test_app_without_weather_authority_must_delegate_to_weather_app():
    backend = RecordingKernel()
    broker = AppRequestBroker()
    weather_permissions = AppPermissionProfile(
        app_id="weather",
        kernel=(KernelCapabilityGrant("weather.authoritative.read"),),
    )
    planner_permissions = AppPermissionProfile(
        app_id="planner",
        peers=(AppPeerGrant("weather", ("forecast.current",)),),
    )
    weather_port = KernelPort(backend, weather_permissions, "user-1", broker)
    planner_port = KernelPort(backend, planner_permissions, "user-1", broker)

    def weather_endpoint(request):
        result = weather_port.query(
            "weather.authoritative.read", {"city": request.payload["city"]}
        )
        return AppResponse(
            request_id=request.request_id,
            target_app_id="weather",
            ok=result.ok,
            result=result.result,
        )

    broker.register("weather", weather_endpoint)

    with pytest.raises(CapabilityDenied):
        planner_port.query("weather.authoritative.read", {"city": "海岚市"})

    response = planner_port.request_app(
        "weather", "forecast.current", {"city": "海岚市"}
    )

    assert response.ok
    assert response.result == {"condition": "rain", "source": "kernel"}
    assert backend.queries[0][0].source_app_id == "weather"
    assert broker.log[0]["source_app_id"] == "planner"
    assert broker.log[0]["target_app_id"] == "weather"


def test_merchant_delegates_payment_while_bank_can_spend_directly():
    backend = RecordingKernel()
    broker = AppRequestBroker()
    bank_permissions = AppPermissionProfile(
        app_id="bank",
        kernel=(
            KernelCapabilityGrant(
                "payment.execute",
                resources=("account:user-1",),
                constraints={"max_amount": 5000},
            ),
        ),
    )
    merchant_permissions = AppPermissionProfile(
        app_id="merchant",
        peers=(AppPeerGrant("bank", ("payment.capture",)),),
    )
    bank_port = KernelPort(backend, bank_permissions, "user-1", broker)
    merchant_port = KernelPort(backend, merchant_permissions, "user-1", broker)
    endpoint_calls = []

    def bank_endpoint(request):
        endpoint_calls.append(request.request_id)
        result = bank_port.intent(
            "payment.execute",
            request.payload,
            resource_ref="account:user-1",
            idempotency_key=request.idempotency_key,
        )
        return AppResponse(
            request_id=request.request_id,
            target_app_id="bank",
            ok=result.ok,
            result=result.result,
        )

    broker.register("bank", bank_endpoint)

    with pytest.raises(CapabilityDenied):
        merchant_port.intent(
            "payment.execute",
            {"amount": 299},
            resource_ref="account:user-1",
        )

    first = merchant_port.request_app(
        "bank",
        "payment.capture",
        {"amount": 299, "merchant": "merchant"},
        idempotency_key="ORDER-1",
    )
    second = merchant_port.request_app(
        "bank",
        "payment.capture",
        {"amount": 299, "merchant": "merchant"},
        idempotency_key="ORDER-1",
    )

    assert first.ok and second.ok
    assert first.result["payment_id"] == second.result["payment_id"]
    assert len(endpoint_calls) == 1
    assert len(backend.batches) == 1
    batch, grants = backend.batches[0]
    assert batch.source_app_id == "bank"
    assert batch.intents[0].capability == "payment.execute"
    assert grants[0].constraints == {"max_amount": 5000}
    assert broker.log[-1]["cached"] is True


def test_resource_scope_cannot_be_bypassed_by_omitting_resource_ref():
    backend = RecordingKernel()
    permissions = AppPermissionProfile(
        app_id="bank",
        kernel=(
            KernelCapabilityGrant(
                "finance.balance.read", resources=("account:user-1",)
            ),
        ),
    )
    port = KernelPort(backend, permissions, "user-1")

    with pytest.raises(CapabilityDenied):
        port.query("finance.balance.read", {})
    with pytest.raises(CapabilityDenied):
        port.query("finance.balance.read", {}, resource_ref="account:someone-else")

    assert port.query("finance.balance.read", {}, resource_ref="account:user-1").ok


def test_kernel_port_injects_compiler_tenant_scope_into_every_grant():
    backend = RecordingKernel()
    permissions = AppPermissionProfile(
        app_id="medical",
        kernel=(
            KernelCapabilityGrant(
                "workforce.search",
                resources=("workforce-kind:doctor",),
                constraints={
                    "worker_kind": "doctor",
                    "_tenant_operator_ref": "forged-task-value",
                },
            ),
        ),
    )
    port = KernelPort(
        backend,
        permissions,
        "user-1",
        binding={
            "mode": "organization",
            "operator_ref": "ANHE-ORTHO-DEPT",
            "institution_refs": ["anhe-orthopedic"],
            "configuration": {},
        },
    )

    assert port.query(
        "workforce.search",
        {"skill": "骨科"},
        resource_ref="workforce-kind:doctor",
    ).ok

    _, grant = backend.queries[-1]
    assert grant.constraints == {
        "worker_kind": "doctor",
        "_tenant_mode": "organization",
        "_tenant_operator_ref": "ANHE-ORTHO-DEPT",
        "_tenant_institution_refs": ["anhe-orthopedic"],
        "_tenant_provider_scope": {},
    }
