#!/bin/bash 



if [ -n "$1" ]; then

	deviceIp=$1  #setting device IP in a variable that we can re-use in functions parameters.

    continue=1

    while [ "$continue" == 1 ]

    do
        adb shell am start -a com.parkeon.app.maintenance -e loginMethod AUTO_LOGIN -e login m -e password m

        sleep 20

        adb shell am startservice -a com.parkeon.app.maintenance.exit

        sleep 10

    done

else

		printf "\n\n !!! Missing argument. Expected: ./maintenance_loop.sh [deviceIpAddress] !!!\n\n"

fi
