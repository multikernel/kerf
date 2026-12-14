# pylint: disable=protected-access
import libfdt
from kerf.dtc.overlay import OverlayGenerator
from kerf.models import Instance, InstanceResources


def _instance(virtio):
    return Instance(name="web", id=1, resources=InstanceResources(
        cpus=[1], memory_base=0, memory_bytes=128 << 20, devices=[], virtio=virtio))


def test_instance_create_emits_virtio_nodes():
    dtbo = OverlayGenerator()._create_overlay_dtb({"web": _instance(["net"])}, {}, set())
    fdt = libfdt.Fdt(dtbo)
    node = fdt.path_offset("/fragment@0/__overlay__/instance-create/resources/virtio/net@0")
    assert fdt.getprop(node, "device-id").as_uint32() == 1
    assert fdt.getprop(node, "queues").as_uint32() == 2
    assert fdt.getprop(node, "queue-size").as_uint32() == 256


def test_no_virtio_no_node():
    dtbo = OverlayGenerator()._create_overlay_dtb({"web": _instance([])}, {}, set())
    fdt = libfdt.Fdt(dtbo)
    assert fdt.path_offset("/fragment@0/__overlay__/instance-create/resources/virtio",
                           quiet=[libfdt.FDT_ERR_NOTFOUND]) < 0


def _virtio_node(virtio, name):
    dtbo = OverlayGenerator()._create_overlay_dtb({"web": _instance(virtio)}, {}, set())
    fdt = libfdt.Fdt(dtbo)
    return fdt, fdt.path_offset(
        f"/fragment@0/__overlay__/instance-create/resources/virtio/{name}")


def test_rng_kind():
    fdt, node = _virtio_node(["rng"], "rng")
    assert fdt.getprop(node, "device-id").as_uint32() == 4
    assert fdt.getprop(node, "queues").as_uint32() == 1


def test_snd_kind():
    fdt, node = _virtio_node(["snd"], "snd")
    assert fdt.getprop(node, "device-id").as_uint32() == 25
    assert fdt.getprop(node, "queues").as_uint32() == 4


def test_named_devices():
    for name in ("keyboard", "pointer"):
        fdt, node = _virtio_node(["input:keyboard", "input:pointer"], name)
        assert fdt.getprop(node, "device-id").as_uint32() == 18
        assert fdt.getprop(node, "queues").as_uint32() == 2


def test_duplicate_name_rejected():
    import pytest
    from kerf.dtc.overlay import virtio_nodes

    with pytest.raises(ValueError):
        virtio_nodes(["input", "input"])
    with pytest.raises(ValueError):
        virtio_nodes(["sound"])
    with pytest.raises(ValueError):
        virtio_nodes(["gpu:a-name-longer-than-the-kernel-keeps"])


def test_kernel_kind_unchanged():
    fdt, node = _virtio_node(["net", "gpu"], "net@0")
    assert fdt.getprop(node, "device-id").as_uint32() == 1
    fdt, node = _virtio_node(["net", "gpu"], "gpu")
    assert fdt.getprop(node, "device-id").as_uint32() == 16


def test_a_net_device_may_carry_its_host_side_address():
    import pytest
    from kerf.dtc.overlay import virtio_addresses, virtio_nodes
    specs = ["blk", "net:192.168.1.50", "net", "net:192.168.1.51"]
    assert virtio_addresses(specs) == {1: "192.168.1.50", 3: "192.168.1.51"}
    assert virtio_nodes(specs)[1] == ("net@1", "net")
    for bad in (["net:eth0"], ["net:fe80::1"], ["net:192.168.1.50", "net:192.168.1.50"]):
        with pytest.raises(ValueError):
            virtio_nodes(bad)


def test_instance_create_carries_its_numa_node():
    instance = _instance([])
    instance.resources.numa_node = 1
    fdt = libfdt.Fdt(OverlayGenerator()._create_overlay_dtb({"web": instance}, {}, set()))
    resources = fdt.path_offset("/fragment@0/__overlay__/instance-create/resources")

    assert fdt.getprop(resources, "numa-nodes").as_uint32() == 1


def test_instance_create_without_a_node_leaves_it_to_the_kernel():
    fdt = libfdt.Fdt(OverlayGenerator()._create_overlay_dtb({"web": _instance([])}, {}, set()))
    resources = fdt.path_offset("/fragment@0/__overlay__/instance-create/resources")

    assert fdt.getprop(resources, "numa-nodes", quiet=(libfdt.NOTFOUND,)) == -libfdt.NOTFOUND
