#!/bin/bash


for ip in {2..254}
do
     ping -c 2 10.42.0.$ip
    
done

