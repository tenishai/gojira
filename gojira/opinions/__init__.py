"""Gojira's opinions, loaded from data files in this package.

The opinions are the product: visible, documented, overridable.
"""

import logging
from importlib import resources

import yaml
from pydantic import BaseModel

log = logging.getLogger(__name__)


class Resources(BaseModel):
    cpu: str
    memory: str
    gpu: int | None = None


class HPA(BaseModel):
    target_cpu_percent: int
    min_replicas: int
    max_replicas: int
    # No class sets this; gojira.yaml's overrides.hpa.memory can. A memory
    # target scales on the resource many proxies and caches actually exhaust.
    target_memory_percent: int | None = None


class Probe(BaseModel):
    type: str  # http | tcp | exec
    path: str | None = None
    # Seconds the kubelet waits for an answer; None = Kubernetes' default of 1.
    # One second is short for a single process that also does work: a busy
    # moment reads as a dead one, and three in a row restart the pod.
    timeout_seconds: int | None = None


class WorkloadClass(BaseModel):
    name: str
    requests: Resources
    limits: Resources
    hpa: HPA | None = None
    probes: dict[str, Probe] = {}
    # Deployment strategy override; None = Kubernetes default (RollingUpdate).
    # The agent class sets Recreate: Slack Socket Mode tolerates exactly one
    # live consumer per app token, and RollingUpdate's surge pod briefly runs
    # two — events split round-robin during every deploy.
    strategy: str | None = None
    # Seconds a pod keeps answering after it is told to stop, before the stop
    # signal reaches the app (a preStop pause); 0 = none. Behind a load
    # balancer that sends to pods directly, the pod is told to stop before it
    # leaves the balancer's list, so without a pause a roll fails the requests
    # that land in that gap. The grace period is raised by the same amount.
    stop_pause_seconds: int = 0


class SizingOpinions(BaseModel):
    ephemeral_storage: dict[str, str]
    classes: dict[str, WorkloadClass]


def load_sizing() -> SizingOpinions:
    raw = yaml.safe_load(
        resources.files("gojira.opinions").joinpath("sizing.yaml").read_text()
    )
    classes = {
        name: WorkloadClass(name=name, **spec) for name, spec in raw["classes"].items()
    }
    log.debug("loaded sizing opinions: %s", list(classes))
    return SizingOpinions(ephemeral_storage=raw["ephemeral_storage"], classes=classes)


WORKLOAD_CLASSES = ("web", "worker", "cron", "heavy", "gpu", "agent", "gateway")
