#!/bin/bash


if [ -n "$1" ]; then

#Loop that increments device brightness value. 

 brightnessValue=0
#for brightnessValue in {0..100}
while [ $brightnessValue -lt 105 ]
do
	#pushing the new value in the json file
	echo '{"brightness":"'$brightnessValue'"}' > brightness.json
	#logging that we incremented the value of brightness
	printf "\n\n** Incrementing brightness to %s **\n\n" "$brightnessValue"
	#sending the new brightness value to the device with an API rest request
	curl -X POST -H "Content-Type: application/json" -d @brightness.json http://$1:8200/configuration/system/screen/brightness 
	#incrementing brightness
	let "brightnessValue+=5"
	#to avoid single-core devices to do too much jumps, we set a pause of 2sc between every loop
	sleep 2 


done

#When exiting the loop, we're bringing back the brightness value to 50 and send it
printf "\n\nSetting brightness back to 50 \n\n"

echo '{"brightness":"50"}' > brightness.json

curl -X POST -H "Content-Type: application/json" -d @brightness.json http://$1:8200/configuration/system/screen/brightness 


else

	echo "Missing argument. Expected: BrightnessUp deviceIpAddress"

fi