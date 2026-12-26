# Headless Blender render worker for RunPod Serverless (studio long-form pipeline).
# Blender 4.5.14 LTS to match the production pipelines exactly: a shot renders the same here as on
# the RTX 3060. EEVEE needs an OpenGL context, so the image asks the NVIDIA container runtime for the
# "graphics" driver capability (EGL), not only "compute". If a host refuses it, the selftest says so.
FROM nvidia/cuda:12.4.1-base-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics,video \
    PYTHONUNBUFFERED=1 \
    BLENDER=/opt/blender/blender

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip ca-certificates curl xz-utils ffmpeg \
        libegl1 libgl1 libglvnd0 libglx0 libopengl0 libgles2 \
        libx11-6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxkbcommon0 libsm6 libice6 libxext6 \
        libvulkan1 xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

# glvnd needs to know the NVIDIA EGL vendor library is there; the runtime mounts the library itself.
RUN mkdir -p /usr/share/glvnd/egl_vendor.d && \
    printf '{"file_format_version":"1.0.0","ICD":{"library_path":"libEGL_nvidia.so.0"}}\n' \
      > /usr/share/glvnd/egl_vendor.d/10_nvidia.json

ARG BLENDER_VERSION=4.5.14
RUN curl -fsSL "https://download.blender.org/release/Blender4.5/blender-${BLENDER_VERSION}-linux-x64.tar.xz" \
      | tar -xJ -C /opt && mv /opt/blender-${BLENDER_VERSION}-linux-x64 /opt/blender && \
    /opt/blender/blender --version | head -1

RUN pip3 install --no-cache-dir runpod==1.12.0
COPY handler.py nvgl.py render_job.py selftest_scene.py /worker/
# Fail the build, not a job: every volume path stays under longform/, delete takes only a job folder, gzip unpacks
# with a cap, out_dir is checked before rendering, blend_url refuses http and private addresses (2026-12-26).
COPY test_volume.py /worker/
RUN python3 /worker/test_volume.py
# Azure stopped mounting the driver's GL libraries (2026-12-26): nvgl.py fetches libnvidia-gl matching the host
# driver at start-up (hash checked against NVIDIA's repo index). Its checks use a fake package, no network.
COPY test_nvgl.py /worker/
RUN python3 /worker/test_nvgl.py
WORKDIR /worker
CMD ["python3", "-u", "/worker/handler.py"]
