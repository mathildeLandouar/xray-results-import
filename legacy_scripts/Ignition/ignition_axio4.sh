#!/bin/bash

	
	if [ -n "$1" ]; then

		deviceIp=$1  #setting device IP in a variable that we can re-use in functions parameters.

		getUseIgnitionApiValue(){  #Function that checks if the ingnotion status is 1 in power/companion parameters
			useIgnApi=$(curl -X GET http://$1:8200/configuration/system/power/companion/useIgnition | grep -Eo '[0-1]{1}')
			echo "$useIgnApi"
		}

		setUseIgnValueAndReboot(){ #Function that set the ignition status for the test

			adb shell am startservice -a com.parkeon.action.SET_HW_POWER_CONFIGURATION -e use_ign 0 -e use_engine 1 --ez applyNow true use_ign=1
				
			adb connect $1

			sleep 2
			
			adb reboot

			sleep 180

			adb connect $1

			sleep 3
		}

		getIgnitionValue(){ #Function that get the value of use_ign in config_summary file in device

			ignParam=$(adb shell cat /sys/pkn_links/axio4_companion/power/config_summary | grep -E "use_ign")

			useIgnValue=$(echo $ignParam | grep -Eo  '[0-1]{1}' | head -1)

			echo "$useIgnValue"

		}

		returnTestResult() { #Function that returns a test result

			if [ "$(getIgnitionValue)" == 1 ]; then

				printf "\n Use ignition is set to 1, meaning the test is Ok.\n"

			else

				printf "\n Use ignition is set to 0. It might be a bug. Check out. \n"

			fi

		}

			printf "\n ========= checking your ignition status ============= \n\n"  

			if [ "$(getUseIgnitionApiValue $deviceIp)" != 1 ]; then

				printf "\n\nYour device ignition signal seems to be OFF. Trying to turn it ON...\n\n"
		
				curl -X POST -H "Content-Type: application/json" -d @ignition.json http://$1:8200/configuration/system/power/companion/useIgnition

				if [ "$(getUseIgnitionApiValue $deviceIp)" == 1 ]; then

				printf "\n Success! Beginning the test now. \n"

				setUseIgnValueAndReboot $deviceIp

				returnTestResult

				else

					printf "\n\nIt seems that your device ignition signal can't be turn ON. Check if you have such functionnality on your device and if it can be set\n\n"
				
				fi

			else

				printf "\n\n ========= Your ignition status is ON, beginning the test ! ========= \n\n"

				setUseIgnValueAndReboot $deviceIp

				returnTestResult

			fi


	else

		printf "\n\n !!! Missing argument. Expected:ignition_axio4.sh [deviceIpAddress] !!!\n\n"

	fi

	
	