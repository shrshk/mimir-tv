// mimir-tv.app: starts mimir-tv's Python program and stays its parent, so macOS asks for, lists and remembers
// permissions as "mimir-tv" (this app's signature), not as a shared python3.x that every update replaces.
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>

extern char **environ;
static volatile pid_t child;

static void pass_on(int sig) {
    if (child > 0) kill(child, sig);
}

int main(int argc, char **argv) {
    (void)argc;
    const char *home = getenv("HOME");
    char program[1024];
    if (!home || snprintf(program, sizeof program, "%s/.local/bin/mimir-tv", home) >= (int)sizeof program) return 78;
    const int passed[] = {SIGTERM, SIGINT, SIGHUP, SIGUSR1};  // USR1: mimir-tv writes its threads to the log
    sigset_t held, before;
    sigemptyset(&held);
    for (size_t i = 0; i < sizeof passed / sizeof *passed; i++) sigaddset(&held, passed[i]);
    sigprocmask(SIG_BLOCK, &held, &before);  // a signal during the start waits until there is a child to get it
    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setsigmask(&attr, &before);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK);
    setenv("MIMIR_TV_APP", "1", 1);  // alerts then name this app
    argv[0] = program;
    pid_t pid;
    int failed = posix_spawn(&pid, program, NULL, &attr, argv, environ);
    if (failed) {
        fprintf(stderr, "mimir-tv.app: can't start %s: %s\n", program, strerror(failed));
        return 71;
    }
    child = pid;
    struct sigaction act = {.sa_handler = pass_on, .sa_flags = SA_RESTART};
    for (size_t i = 0; i < sizeof passed / sizeof *passed; i++) sigaction(passed[i], &act, NULL);
    sigprocmask(SIG_SETMASK, &before, NULL);
    int status;
    while (waitpid(pid, &status, 0) < 0)
        if (errno != EINTR) return 71;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
