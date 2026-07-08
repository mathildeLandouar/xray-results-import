#!/bin/bash

deviceIp=$1

getUseIgnitionApiValue(){
			useIgnApi=$(curl -X GET http://$1:8200/configuration/system/power/companion/useIgnition | grep -Eo '[0-1]{1}')
			echo $useIgnApi
		}

echo $(( $(getUseIgnitionApiValue $deviceIp) +2 ))


