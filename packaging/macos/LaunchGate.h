#ifndef JR_LAUNCH_GATE_H
#define JR_LAUNCH_GATE_H

#include <stdbool.h>
#include <limits.h>

/* Owned exclusively by the AppKit main thread. No launch on a duplicate event. */
typedef enum { JRReady, JRInstalling, JRCancelled, JRNoLaunch, JRLaunched } JRPhase;
typedef struct {
    JRPhase phase;
    unsigned uid;
} JRGate;

static inline bool jr_begin(JRGate *g, unsigned uid, bool sameUser, bool interactive,
                            bool approved, bool pkgVerified, bool appIdle) {
    if (g->phase != JRReady) return false;
    g->phase = JRNoLaunch;
    if (uid < 501 || uid == UINT_MAX || !sameUser || !interactive ||
        !approved || !pkgVerified || !appIdle) return false;
    g->uid = uid;
    g->phase = JRInstalling;
    return true;
}

static inline void jr_cancel(JRGate *g) {
    if (g->phase == JRReady || g->phase == JRInstalling) g->phase = JRCancelled;
}

static inline bool jr_finish(JRGate *g, unsigned uid, bool sameUser, bool interactive,
                             bool exitedNormally, int status, bool bundleVerified, bool appIdle) {
    if (g->phase != JRInstalling) return false;
    g->phase = JRNoLaunch;
    if (uid != g->uid || !sameUser || !interactive || !exitedNormally || status != 0 ||
        !bundleVerified || !appIdle) return false;
    g->phase = JRLaunched;
    return true;
}

#endif
