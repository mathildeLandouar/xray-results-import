#!/bin/bash



	
	adb pull /mnt/sdcard/logs ~/logsToAnalyze


	logExporterErr=$(cat ~/logsToAnalyze/logcat.txt | grep -E "E LogExporter" | tee ~/errLogExporter.txt)




