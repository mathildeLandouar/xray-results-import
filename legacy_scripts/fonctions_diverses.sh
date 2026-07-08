CheckBootlog() {

#checking the bootlog file


	bootlogCheck=$(adb shell cat /dev/pkn_bootlog)
	bootlogIntegrity=$(adb shell cat /dev/pkn_bootlog | grep -E "UNKNOWN")

		if [ -z "$bootlogCheck" ] || [ -n "$bootlogIntegrity" ]; then

			if [ -n "$bootlogIntegrity" ]; then
				printf " \n\n *** Bootlogs file integrity appears to be compromised. Dumping the pkn_bootlog file. You can consult it for more details. ***\n\n"
				adb shell cat /dev/pkn_bootlog | tee pkn_bootlog.txt
				printf "*** pkn_bootlog dumped in home directory ***"
			fi

			printf " *** An issue occured with the bootlog file. *** "
			printf " ** dumping dmesg to analyze and gather informations **"
			adb shell dmesg > ~/dmesg.txt 
			printf " ** dmesg dumped in home directory **"
			printf " ** dumping mtd0 to analyze and gather informations **"
			adb shell dd if=/dev/mtd0 of=/mnt/sdcard/mtd0-dump.txt
			adb pull /mnt/sdcard/bootlog-dump.txt ~/
			printf " ** mtd0 dumped in home directory **"
			printf " ** dumping mtd0 in binary datas to analyze and gather informations **"
			adb shell dd if=/dev/mtd0 of=/mnt/sdcard/mtd0-hexdump.bin
			adb pull /mnt/sdcard/bootlog-hexdump.bin ~/
			printf " ** mtd0 in binary datas dumped in home directory **"
		else

			printf "***************** Bootlog file has been properly written and its integrity doesn't seems to be compromised ********************"

		fi
}

CheckBootTimeAxio4(){

	dmesgFile=$(adb shell dmesg > ~/dmesg.txt)
	
	bootCompletedKernel=$(cat ~/dmesg.txt | grep boot_completed | tail -1)


	#Checking if boot has finished
	if [ -n "$bootCompletedKernel" ]; then

		#Catching the digits in the boot_completed line to get the boot time

		bootTimingPrecise=$(echo $bootCompletedKernel | grep -Eo '[0-9]{1,2}.[0-9]{1}')

		#Rounding the boot time to one number after coma

		bootTimingPreciseRound=$(echo $bootTimingPrecise | awk  '{print($1)}')

		#Doing the same as above, but not rounding it after coma to assure comparison

		bootTiming=$(echo $bootCompletedKernel | grep -Eo '[0-9]{1,2}')

		bootTimingRound=$(echo $bootTiming | awk  '{print($1)}')


			#Doing a comparison between seconds of boot time and 120. In the return sentence, we put a more precise value.
			if [ $bootTimingRound -lt 120 ]; then
					printf "\n\n\n***CONGRATULATIONS!!!***\n** Boot time took less than 2 minutes ( $bootTimingPreciseRound seconds to be exact)! *** \n\n"
					
			else
					printf "***!!!! The boot time was over 2 minutes ( $bootTimingPreciseRound seconds to be exact)!!!***\n\n\n **Looks like we have a lack of performance**\n\n\n"
					
			fi
		
	#Display message if boot isn't finished.	
	else 
		printf "\n\n\n *** Device hasn't finished to boot *** \n *** Please launch this command again in a few minutes *** \n ***Thank you ! *** \n"

	fi

}