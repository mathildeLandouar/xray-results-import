#!/bin/bash 

#Vérfication qu'une ip device a bien été entrée : 
if [ $# -ne 1 ]; then
    echo "Cette commande s'utilise avec l'adresse IP du périphérique. Exemple : ./GPIO_check.sh 10.42.0.118. Merci de renseigner l'ip du device concerné"
    exit 1

fi

#Récupération de l'adresse IP du device : 
device_ip=$1

#Connexion au device : 
adb connect "$device_ip"

#Vérification de la connexion au device : 
adb devices | grep "$device_ip:" 

if [ $? -eq 0 ]; then
    echo "la connexion au device a été réalisée avec succès" 

    adb shell cat /sys/pkn_links/gpio/ign/value
    
    
    adb shell cat /sys/pkn_links/gpio/xout_1/value && echo 1 > /sys/pkn_links/gpio/xout_1/value && cat /sys/pkn_links/gpio/xout_1/value

else 
    echo "échec de la connexion au device" 
fi

