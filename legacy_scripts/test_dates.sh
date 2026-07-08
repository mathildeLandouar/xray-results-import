#!/bin/bash
	
	# *** the following script is only functional on Axio4 for now since the dmesg doesn't seem to have the same format on Axio2 and is not reachable on handed devices ***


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

