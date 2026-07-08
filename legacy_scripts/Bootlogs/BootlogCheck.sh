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
