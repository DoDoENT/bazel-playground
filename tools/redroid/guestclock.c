#include <sys/syscall.h>
#include <sys/timerfd.h>
#include <time.h>
#include <unistd.h>

// Android 12's alarm service needs working timers even though this guest
// cannot wake the host. Only system_server (AID_SYSTEM) needs this change.
__attribute__( ( visibility( "default" ) ) ) int timerfd_create( clockid_t clock, int flags )
{
    if ( getuid() == 1000 )
    {
        switch ( clock )
        {
            case CLOCK_BOOTTIME_ALARM: clock = CLOCK_BOOTTIME; break;
            case CLOCK_REALTIME_ALARM: clock = CLOCK_REALTIME; break;
        }
    }
    return syscall( SYS_timerfd_create, clock, flags );
}
