#!/bin/bash 

#checking the bootlog file


	bootlogCheck=$(adb shell cat /dev/pkn_bootlog)
	
	bootlogIntegrity=$(adb shell cat /dev/pkn_bootlog | grep -E "UNKNOWN")

		if [ -z "$bootlogCheck" ] || [ -n "$bootlogIntegrity" ]; then

			if [ -n "$bootlogIntegrity" ]; then
				printf " \n\n *** Bootlogs file integrity appears to be compromised. Dumping the pkn_bootlog file. You can consult it for more details. ***\n\n"
				adb shell cat /dev/pkn_bootlog | tee pkn_bootlog.txt
				printf "*** pkn_bootlog dumped in home directory ***\n\n"
			fi

			printf " *** An issue occured with the bootlog file. *** \n\n"
			printf " ** dumping dmesg to analyze and gather informations **\n\n"
			adb shell dmesg > ~/dmesg.txt 
			printf " ** dmesg dumped in home directory **\n\n"
			printf " ** dumping mtd0 to analyze and gather informations **\n\n"
			adb shell dd if=/dev/mtd0 of=/mnt/sdcard/mtd0-dump.txt
			adb pull /mnt/sdcard/bootlog-dump.txt ~/
			printf " ** mtd0 dumped in home directory **\n\n"
			printf " ** dumping mtd0 in binary datas to analyze and gather informations **\n\n"
			adb shell dd if=/dev/mtd0 of=/mnt/sdcard/mtd0-hexdump.bin
			adb pull /mnt/sdcard/bootlog-hexdump.bin ~/
			printf " ** mtd0 in binary datas dumped in home directory **\n\n"
		else

			printf "\n\n\n***************** Bootlog file has been properly written and its integrity doesn't seems to be compromised ********************\n\n"

		fi



#to keep just in case

checkPoint=0
 
while [ "$checkPoint" == 0 ]
do
	adb logcat -t 10000 -v threadtime | tee ~/deviceBootLogs.txt

	platformReady=$(cat ~/deviceBootLogs.txt | grep -iE "Send sticky broadcast with action='com.parkeon.action.PLATFORM_READY'")

	
	if [ -n "$platformReady" ]; then

		logFile=~/deviceBootLogs.txt

		#Recuperation of the 2 logs indicating the beginning and the end of boot 

		#Beginning of boot :
		BeginningOfMain=$(cat $logFile | grep -E -m 1 "SELinux : SELinux: Loaded service_contexts from")

		if [ -n "$BeginningOfMain" ]; then

			#End of boot :
			#platformReady=$(cat $logFile | grep -iE "Send sticky broadcast with action='com.parkeon.action.PLATFORM_READY'")

			#Catching the date time in the logs: 
			dateBeginninfOfMain=$(echo $BeginningOfMain | grep -Eo '[[:digit:]]{2}-[[:digit:]]{2} [[:digit:]]{2}:[[:digit:]]{2}:[[:digit:]]{2}' )
			##datePlatformReady=$(echo $platformReady | grep -Eo '[[:digit:]]{2}-[[:digit:]]{2} [[:digit:]]{2}:[[:digit:]]{2}:[[:digit:]]{2}' )

			##Isolating the time : 
			#timeBeginningOfMain=$(echo $dateBeginninfOfMain | grep -Eo '[[:digit:]]{2}:[[:digit:]]{2}:[[:digit:]]{2}' )
			#timePlatformReady=$(echo $datePlatformReady | grep -Eo '[[:digit:]]{2}:[[:digit:]]{2}:[[:digit:]]{2}' )

			#Parsing the time in seconds:
			#BeginningOfMainInSecond=$(echo $timeBeginningOfMain | awk -F: '{ print ($1 * 3600) + ($2 *60) + $3 }')
			#PlatformReadyInSecond=$(echo $timePlatformReady | awk -F: '{ print ($1 * 3600) + ($2 *60) + $3 }')

			#Boot end time minus boot start time gives us the boot time in seconds: 
			#BootTimeInSeconds=$(($PlatformReadyInSecond-$BeginningOfMainInSecond))


			#Comparison to check if the boot time took more or less than 2 minutes and return personnal messages depending on the result : 

			#if [ $BootTimeInSeconds -lt 120 ]; then
				printf "\n\n\n***CONGRATULATIONS!!!***\n** Boot time took less than 2 minutes ( $BootTimeInSeconds seconds to be exact)! *** \n\n"
				
			#else
				printf "***!!!! The boot time was over 2 minutes ( $BootTimeInSeconds seconds to be exact)!!!***\n\n\n **Looks like we have a lack of performance**\n\n\n"
				
			fi
		else
			printf "\n\n\n*** The log of boot beginning couldn't be found ***\n\n\n"
		fi

		checkPoint=1

	fi

done