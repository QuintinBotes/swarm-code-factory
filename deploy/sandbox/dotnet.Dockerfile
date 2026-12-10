# SCF sandbox image — .NET (#598). The .NET 10 SDK from the official image on the
# locked-down base. Pinned in env as SCF_SANDBOX_IMAGE_DOTNET.
ARG FORGE_SANDBOX_BASE=swarm-code-factory/sandbox-base:latest
ARG SCF_SANDBOX_BASE=${FORGE_SANDBOX_BASE}
FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:aff8e56307cc2389d1b07d60a2d9512402361d445be6e24630e1edf89ae50bcd AS dotnet
FROM ${SCF_SANDBOX_BASE}

USER root
# The SDK's native dependencies on Debian 12.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libicu72 libssl3 libstdc++6 zlib1g tzdata \
 && rm -rf /var/lib/apt/lists/*
COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet

USER 10001:10001
# State and the NuGet cache go to the /tmp tmpfs; the root is read-only.
ENV DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_HOME=/tmp/dotnet \
    NUGET_PACKAGES=/tmp/nuget \
    DOTNET_NOLOGO=1 \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    DOTNET_GENERATE_ASPNET_CERTIFICATE=false
