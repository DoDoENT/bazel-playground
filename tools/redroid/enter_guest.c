#include <sys/mount.h>
#include <sys/syscall.h>
#include <unistd.h>

#include <err.h>

int main( int argc, char ** argv )
{
    if ( getpid() != 1 || argc < 2 )
        errx( 1, "expected a private PID namespace and an init command" );

    // Zygote compares paths across namespaces. A plain chroot would leave
    // the host's test directory in the mount paths seen by Android.
    if ( mount( ".", "/", NULL, MS_MOVE, NULL ) || chroot( "." ) || chdir( "/" ) )
        err( 1, "switch to guest root" );
    if ( syscall( SYS_close_range, 3, ~0U, 0 ) )
        err( 1, "close launcher descriptors" );
    execv( argv[ 1 ], argv + 1 );
    err( 1, "start %s", argv[ 1 ] );
}
