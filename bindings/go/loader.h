#pragma once

#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

// Keep signatures aligned with the Rust exports in src/lib.rs.
typedef struct kt_worker kt_worker;
typedef struct kt_monitor kt_monitor;
typedef struct {
    char *(*open)(kt_worker **, const char *, const char *, size_t);
    char *(*replace_stream)(kt_worker *, size_t);
    char *(*submit)(kt_worker *, size_t, uint64_t, const uint8_t *, size_t);
    char *(*next)(kt_worker *, uint8_t *, uint64_t *, float *);
    char *(*close)(kt_worker *);
    void (*free_error)(char *);
    char *(*observed)(kt_worker **, const char *, const char *, size_t, kt_monitor **, const char *);
    char *(*metrics)(const kt_monitor *, uint8_t, char **);
    void (*reject)(const kt_monitor *);
    void (*free_monitor)(kt_monitor *);
} kt_api;

// Return only a complete table. Copy dlerror() before another loader call or
// a transition back to Go, where execution can resume on a different thread.
static int kt_bind(kt_api *api, const char *path, char *error, size_t capacity) {
    void *lib = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!lib) {
        snprintf(error, capacity, "%s", dlerror());
        return 0;
    }

#define RESOLVE(field, name) do {                                  \
    field = dlsym(lib, #name);                                     \
    if (!field) {                                                  \
        snprintf(error, capacity, "missing symbol " #name);        \
        dlclose(lib);                                              \
        return 0;                                                  \
    }                                                              \
} while (0)

    uint32_t (*version)(void);
    RESOLVE(version, kt_abi_version);
    uint32_t abi = version();
    if (abi != 1) {
        snprintf(error, capacity, "expected ABI 1, found ABI %u", abi);
        dlclose(lib);
        return 0;
    }
    RESOLVE(api->open, kt_open);
    RESOLVE(api->replace_stream, kt_replace_stream);
    RESOLVE(api->submit, kt_submit);
    RESOLVE(api->next, kt_next);
    RESOLVE(api->close, kt_close);
    RESOLVE(api->free_error, kt_free_error);
#undef RESOLVE
    // ABI 1 extensions. A pre-metrics library still supports ordinary workers.
    api->observed = dlsym(lib, "kt_open_observed");
    api->metrics = dlsym(lib, "kt_export");
    api->reject = dlsym(lib, "kt_reject");
    api->free_monitor = dlsym(lib, "kt_free_monitor");
    // Keep the library loaded for the process-wide ONNX Runtime environment.
    return 1;
}

// cgo calls C functions directly, so dispatch through the validated table here.
static char *kt_open(const kt_api *api, kt_worker **w, const char *runtime,
                     const char *model, size_t streams) {
    return api->open(w, runtime, model, streams);
}
static char *kt_replace_stream(const kt_api *api, kt_worker *w, size_t stream) {
    return api->replace_stream(w, stream);
}
static char *kt_submit(const kt_api *api, kt_worker *w, size_t stream,
                       uint64_t token, const uint8_t *pcm, size_t len) {
    return api->submit(w, stream, token, pcm, len);
}
static char *kt_next(const kt_api *api, kt_worker *w, uint8_t *received,
                     uint64_t *token, float *score) {
    return api->next(w, received, token, score);
}
static char *kt_close(const kt_api *api, kt_worker *w) {
    return api->close(w);
}
static void kt_free_error(const kt_api *api, char *message) {
    api->free_error(message);
}

static int kt_has_metrics(const kt_api *api) {
    return api->observed && api->metrics && api->reject && api->free_monitor;
}
static char *kt_open_observed(const kt_api *api, kt_worker **w, const char *runtime,
                             const char *model, size_t streams, kt_monitor **m, const char *pool) {
    return api->observed(w, runtime, model, streams, m, pool);
}
static char *kt_export(const kt_api *api, kt_monitor *m, uint8_t otlp, char **data) {
    return api->metrics(m, otlp, data);
}
static void kt_reject(const kt_api *api, kt_monitor *m) { api->reject(m); }
static void kt_free_monitor(const kt_api *api, kt_monitor *m) { api->free_monitor(m); }
