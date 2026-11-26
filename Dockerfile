# The build stage runs on the builder's own architecture and cross-compiles:
# Go needs no emulation for that, so an arm64 image costs seconds, not minutes.
FROM --platform=$BUILDPLATFORM golang:1.23-alpine AS build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH \
    go build -trimpath -ldflags="-s -w" -o /out/ai-waker .

FROM alpine:3.20
RUN apk add --no-cache ca-certificates tzdata wget
COPY --from=build /out/ai-waker /usr/local/bin/ai-waker
EXPOSE 8080 8081
ENTRYPOINT ["/usr/local/bin/ai-waker"]
