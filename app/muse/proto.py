"""Protobuf message classes for the muse.ai "hatch" Noise tunnel.

The wire format (derived from the web client bundle, see nikships/muse-cli,
MIT License):

    NoiseTransportFrame { chunk_id, chunk_index, total_chunks, payload }
      payload -> hatch.noise.ServiceRequest { service, payload }
        payload -> hatch.noise.ServiceFrame {
                     stream_id, oneof kind {
                        ApplicationRequest, ApplicationResponse,
                        BodyChunk, Reset } }

Instead of shipping the opaque descriptor blobs the upstream projects use, the
file descriptors are built here in code, so the schema is readable and
versioned with this project.
"""

from __future__ import annotations

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_F = descriptor_pb2.FieldDescriptorProto

# protobuf field types
_T_INT64 = _F.TYPE_INT64
_T_UINT32 = _F.TYPE_UINT32
_T_BOOL = _F.TYPE_BOOL
_T_STRING = _F.TYPE_STRING
_T_BYTES = _F.TYPE_BYTES
_T_MESSAGE = _F.TYPE_MESSAGE
_T_ENUM = _F.TYPE_ENUM
_L_OPT = _F.LABEL_OPTIONAL
_L_REP = _F.LABEL_REPEATED

SERVICE_DAEMON = 0
SERVICE_SENTINEL = 1
SERVICE_VAULT = 2
SERVICE_AUTHD = 3
SERVICE_SSH_ACCESS = 4
SERVICE_YOLK = 5
SERVICE_IDS = {
    "daemon": SERVICE_DAEMON,
    "sentinel": SERVICE_SENTINEL,
    "vault": SERVICE_VAULT,
    "authd": SERVICE_AUTHD,
    "ssh_access": SERVICE_SSH_ACCESS,
    "yolk": SERVICE_YOLK,
}


def _field(msg, name, number, ftype, type_name=None, label=_L_OPT, oneof=None):
    f = msg.field.add()
    f.name = name
    f.number = number
    f.type = ftype
    f.label = label
    if type_name:
        f.type_name = type_name
    if oneof is not None:
        f.oneof_index = oneof
    return f


def _build_pool() -> descriptor_pool.DescriptorPool:
    pool = descriptor_pool.DescriptorPool()

    # -- ingress_rev_proxy/noise_transport.proto ---------------------------
    transport = descriptor_pb2.FileDescriptorProto()
    transport.name = "noise_transport.proto"
    transport.package = "ingress_rev_proxy"
    transport.syntax = "proto3"
    frame = transport.message_type.add()
    frame.name = "NoiseTransportFrame"
    _field(frame, "chunk_id", 1, _T_INT64)
    _field(frame, "chunk_index", 2, _T_UINT32)
    _field(frame, "total_chunks", 3, _T_UINT32)
    _field(frame, "payload", 4, _T_BYTES)
    pool.Add(transport)

    # -- hatch/noise_envelope.proto ----------------------------------------
    env = descriptor_pb2.FileDescriptorProto()
    env.name = "noise_envelope.proto"
    env.package = "hatch.noise"
    env.syntax = "proto3"

    svc = env.enum_type.add()
    svc.name = "ServiceType"
    for name, num in (
        ("SERVICE_DAEMON", SERVICE_DAEMON),
        ("SERVICE_SENTINEL", SERVICE_SENTINEL),
        ("SERVICE_VAULT", SERVICE_VAULT),
        ("SERVICE_AUTHD", SERVICE_AUTHD),
        ("SERVICE_SSH_ACCESS", SERVICE_SSH_ACCESS),
        ("SERVICE_YOLK", SERVICE_YOLK),
    ):
        v = svc.value.add()
        v.name = name
        v.number = num

    def _msg(name):
        m = env.message_type.add()
        m.name = name
        return m

    header = _msg("Header")
    _field(header, "key", 1, _T_STRING)
    _field(header, "value", 2, _T_STRING)

    req = _msg("ApplicationRequest")
    _field(req, "verb", 1, _T_STRING)
    _field(req, "path", 2, _T_STRING)
    _field(req, "headers", 3, _T_MESSAGE, ".hatch.noise.Header", _L_REP)
    _field(req, "body", 4, _T_BYTES)
    _field(req, "end_body", 5, _T_BOOL)

    resp = _msg("ApplicationResponse")
    _field(resp, "status", 1, _F.TYPE_INT32)
    _field(resp, "headers", 2, _T_MESSAGE, ".hatch.noise.Header", _L_REP)
    _field(resp, "body", 3, _T_BYTES)
    _field(resp, "end_body", 4, _T_BOOL)

    chunk = _msg("BodyChunk")
    _field(chunk, "data", 1, _T_BYTES)
    _field(chunk, "end_body", 2, _T_BOOL)

    reset = _msg("Reset")
    _field(reset, "code", 1, _T_ENUM, ".hatch.noise.Reset.Code")
    _field(reset, "reason", 2, _T_STRING)
    rc = reset.enum_type.add()
    rc.name = "Code"
    for name, num in (
        ("CODE_UNSPECIFIED", 0),
        ("CANCELLED", 1),
        ("TIMEOUT", 2),
        ("PROTOCOL_ERROR", 3),
        ("REFUSED_STREAM", 4),
        ("INTERNAL_ERROR", 5),
        ("SERVICE_UNAVAILABLE", 6),
    ):
        v = rc.value.add()
        v.name = name
        v.number = num

    sframe = _msg("ServiceFrame")
    _field(sframe, "stream_id", 1, _T_INT64)
    sframe.oneof_decl.add().name = "kind"
    _field(sframe, "request", 2, _T_MESSAGE, ".hatch.noise.ApplicationRequest", oneof=0)
    _field(sframe, "response", 3, _T_MESSAGE, ".hatch.noise.ApplicationResponse", oneof=0)
    _field(sframe, "body_chunk", 4, _T_MESSAGE, ".hatch.noise.BodyChunk", oneof=0)
    _field(sframe, "reset", 5, _T_MESSAGE, ".hatch.noise.Reset", oneof=0)

    sreq = _msg("ServiceRequest")
    _field(sreq, "service", 1, _T_ENUM, ".hatch.noise.ServiceType")
    _field(sreq, "payload", 2, _T_BYTES)

    sresp = _msg("ServiceResponse")
    _field(sresp, "payload", 1, _T_BYTES)

    pool.Add(env)
    return pool


_POOL = _build_pool()


def _cls(name: str):
    return message_factory.GetMessageClass(_POOL.FindMessageTypeByName(name))


NoiseTransportFrame = _cls("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _cls("hatch.noise.ServiceRequest")
ServiceResponse = _cls("hatch.noise.ServiceResponse")
ServiceFrame = _cls("hatch.noise.ServiceFrame")
ApplicationRequest = _cls("hatch.noise.ApplicationRequest")
ApplicationResponse = _cls("hatch.noise.ApplicationResponse")
BodyChunk = _cls("hatch.noise.BodyChunk")
Header = _cls("hatch.noise.Header")
